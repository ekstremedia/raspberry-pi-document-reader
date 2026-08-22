"""worker._process: page_done stats aggregation onto run_pages/ocr_runs
(finding 6a) and the cached-render branch — correct page paths, render_ms
staying None on a hit, and falling back to a real render when the new
thumbs validation (finding 7) rejects a stale cache (finding 6d).

ocr_service's render/recognize functions are monkeypatched so no real
subprocess/network call happens; config.STORAGE_DIR points at tmp_path so
the worker's real file writes (log.txt, result.md, page/thumb dirs it
creates) land somewhere disposable.
"""

from __future__ import annotations

import pytest

import config
import db
import ocr_service
import worker


@pytest.fixture
def storage_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "STORAGE_DIR", tmp_path)
    return tmp_path


def _new_pdf_run(name="a.pdf", dpi=150):
    doc_id = db.create_document(name, ".pdf", "qwen3:1.7b", dpi)
    run_id = db.create_ocr_run_and_activate(
        doc_id, "ollama", "qwen3:1.7b", dpi, None)
    return doc_id, run_id


def test_page_done_aggregates_stats_onto_run_and_pages(
        fresh_db, storage_dir, monkeypatch):
    doc_id, run_id = _new_pdf_run()

    def fake_render_pdf(pdf_path, dpi, pages_dir, thumbs_dir, emit,
                        cancelled=None):
        emit("page_count", {"total": 2})
        paths = [pages_dir / "page_0001.png", pages_dir / "page_0002.png"]
        for n in (1, 2):
            emit("page_rendered", {"page": n, "total": 2})
        return paths

    def fake_recognize_images(model, image_paths, emit, page_done,
                              cancelled=None, register_client=None,
                              langs=None):
        page_done(1, "done", "hello",
                  {"prompt_tokens": 10, "eval_tokens": 20, "total_ms": 500}, 500)
        page_done(2, "done", "world",
                  {"prompt_tokens": 7, "eval_tokens": 13, "total_ms": 300}, 300)
        return ["hello", "world"]

    monkeypatch.setattr(ocr_service, "cached_render", lambda *a, **k: None)
    monkeypatch.setattr(ocr_service, "render_pdf", fake_render_pdf)
    monkeypatch.setattr(ocr_service, "recognize_images", fake_recognize_images)

    worker._process(run_id)

    run = db.get_ocr_run(run_id)
    assert run["status"] == "done"
    assert run["prompt_tokens"] == 17
    assert run["eval_tokens"] == 33

    conn = db.get_conn()
    page1 = conn.execute(
        "SELECT * FROM run_pages WHERE run_id = ? AND page_no = 1", (run_id,)
    ).fetchone()
    assert page1["text"] == "hello"
    assert page1["prompt_tokens"] == 10
    assert page1["eval_tokens"] == 20
    assert page1["ms"] == 500

    page2 = conn.execute(
        "SELECT * FROM run_pages WHERE run_id = ? AND page_no = 2", (run_id,)
    ).fetchone()
    assert page2["prompt_tokens"] == 7
    assert page2["eval_tokens"] == 13
    assert page2["ms"] == 300


def test_page_done_all_none_tokens_stays_none_not_zero(
        fresh_db, storage_dir, monkeypatch):
    """Tesseract pages never carry token stats; the run total must stay
    NULL, not become a misleading 0 (the saw_tokens rule)."""
    doc_id, run_id = _new_pdf_run()

    def fake_render_pdf(pdf_path, dpi, pages_dir, thumbs_dir, emit,
                        cancelled=None):
        emit("page_count", {"total": 1})
        return [pages_dir / "page_0001.png"]

    def fake_recognize_images(model, image_paths, emit, page_done,
                              cancelled=None, register_client=None,
                              langs=None):
        page_done(1, "done", "hello", {}, 250)
        return ["hello"]

    monkeypatch.setattr(ocr_service, "cached_render", lambda *a, **k: None)
    monkeypatch.setattr(ocr_service, "render_pdf", fake_render_pdf)
    monkeypatch.setattr(ocr_service, "recognize_images", fake_recognize_images)

    worker._process(run_id)

    run = db.get_ocr_run(run_id)
    assert run["status"] == "done"
    assert run["prompt_tokens"] is None
    assert run["eval_tokens"] is None

    page1 = db.get_conn().execute(
        "SELECT * FROM run_pages WHERE run_id = ? AND page_no = 1", (run_id,)
    ).fetchone()
    assert page1["ms"] == 250
    assert page1["prompt_tokens"] is None
    assert page1["eval_tokens"] is None


def test_cached_render_branch_uses_correct_paths_and_render_ms_none(
        fresh_db, storage_dir, monkeypatch):
    doc_id, run_id = _new_pdf_run()
    base = worker.doc_dir(doc_id)
    pages_dir = base / "pages"
    thumbs_dir = base / "thumbs"
    pages_dir.mkdir(parents=True)
    thumbs_dir.mkdir(parents=True)
    for n in (1, 2):
        (pages_dir / f"page_{n:04d}.png").write_bytes(b"x")
        (thumbs_dir / f"page_{n:04d}.png").write_bytes(b"x")
    ocr_service.record_render(pages_dir, 150, 2)

    seen = {}

    def fake_recognize_images(model, image_paths, emit, page_done,
                              cancelled=None, register_client=None,
                              langs=None):
        seen["paths"] = list(image_paths)
        for n in (1, 2):
            page_done(n, "done", f"page{n}", {}, 10)
        return ["page1", "page2"]

    def fail_render_pdf(*a, **k):
        raise AssertionError("render_pdf must not run on a cache hit")

    monkeypatch.setattr(ocr_service, "render_pdf", fail_render_pdf)
    monkeypatch.setattr(ocr_service, "recognize_images", fake_recognize_images)

    worker._process(run_id)

    assert seen["paths"] == [pages_dir / "page_0001.png",
                             pages_dir / "page_0002.png"]
    run = db.get_ocr_run(run_id)
    assert run["status"] == "done"
    assert run["render_ms"] is None


def test_cached_render_branch_falls_back_when_thumb_missing(
        fresh_db, storage_dir, monkeypatch):
    """finding 7, exercised end to end through the real cached_render:
    a missing thumbnail must force a real re-render, not a cache hit."""
    doc_id, run_id = _new_pdf_run()
    base = worker.doc_dir(doc_id)
    pages_dir = base / "pages"
    thumbs_dir = base / "thumbs"
    pages_dir.mkdir(parents=True)
    thumbs_dir.mkdir(parents=True)
    (pages_dir / "page_0001.png").write_bytes(b"x")
    # Thumbnail deliberately missing.
    ocr_service.record_render(pages_dir, 150, 1)

    called = {"render": False}

    def fake_render_pdf(pdf_path, dpi, pages_dir_, thumbs_dir_, emit,
                        cancelled=None):
        called["render"] = True
        emit("page_count", {"total": 1})
        return [pages_dir_ / "page_0001.png"]

    def fake_recognize_images(model, image_paths, emit, page_done,
                              cancelled=None, register_client=None,
                              langs=None):
        page_done(1, "done", "x", {}, 10)
        return ["x"]

    monkeypatch.setattr(ocr_service, "render_pdf", fake_render_pdf)
    monkeypatch.setattr(ocr_service, "recognize_images", fake_recognize_images)

    worker._process(run_id)

    assert called["render"] is True
    run = db.get_ocr_run(run_id)
    assert run["status"] == "done"


# ----------------------------------------------- OCRCancelled / OCRServiceError

def _doc_with_good_run_then_new_run(model="qwen3:1.7b", dpi=200):
    """A document with one 'done' run (tesseract/150, so F2's model/dpi
    mirroring below is observable), then a second, freshly-activated run
    on a different engine/model/dpi — the one the test drives through
    worker._process()."""
    doc_id = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    good_run = db.create_ocr_run_and_activate(
        doc_id, "tesseract", "tesseract", 150, "nor+eng")
    db.set_document_page_count(doc_id, 1)
    db.init_run_pages(good_run, 1)
    db.set_run_page(good_run, 1, "done", "good text")
    db.finish_ocr_run(good_run)
    db.set_document_status(doc_id, "done")

    run_id = db.create_ocr_run_and_activate(doc_id, "ollama", model, dpi, None)
    return doc_id, good_run, run_id


def test_process_ocr_cancelled_persists_partial_metrics_and_reactivates(
        fresh_db, storage_dir, monkeypatch):
    """F12: a Stop mid-recognize must end the run 'cancelled' with
    whatever partial metrics/tokens the interrupted page(s) carried
    (finding 5's record_run_metrics, not silently discarded), leave
    documents.status 'error' (finding 2/'cancelled' is not a legal
    documents.status), and — per F2 — reactivate_best_run must mirror the
    promoted run's model/dpi back onto the document, not just its id."""
    doc_id, good_run, run_id = _doc_with_good_run_then_new_run()

    def fake_render_pdf(pdf_path, dpi, pages_dir, thumbs_dir, emit,
                        cancelled=None):
        emit("page_count", {"total": 2})
        return [pages_dir / "page_0001.png", pages_dir / "page_0002.png"]

    def fake_recognize_images(model, image_paths, emit, page_done,
                              cancelled=None, register_client=None,
                              langs=None):
        page_done(1, "done", "partial",
                  {"prompt_tokens": 10, "eval_tokens": 20, "total_ms": 500}, 500)
        raise ocr_service.OCRCancelled("Cancelled by user")

    monkeypatch.setattr(ocr_service, "cached_render", lambda *a, **k: None)
    monkeypatch.setattr(ocr_service, "render_pdf", fake_render_pdf)
    monkeypatch.setattr(ocr_service, "recognize_images", fake_recognize_images)

    worker._process(run_id)

    run = db.get_ocr_run(run_id)
    assert run["status"] == "cancelled"
    assert run["render_ms"] is not None
    assert run["total_ms"] is not None
    assert run["prompt_tokens"] == 10
    assert run["eval_tokens"] == 20

    doc = db.get_document(doc_id)
    assert doc["status"] == "error"
    assert doc["error"] == "Stopped by user"
    assert doc["active_run_id"] == good_run
    assert doc["model"] == "tesseract"
    assert doc["dpi"] == 150


def test_process_ocr_service_error_persists_partial_metrics_and_reactivates(
        fresh_db, storage_dir, monkeypatch):
    """F12: same contract as the OCRCancelled branch, for a real OCR
    failure (not a user Stop) mid-recognize."""
    doc_id, good_run, run_id = _doc_with_good_run_then_new_run()

    def fake_render_pdf(pdf_path, dpi, pages_dir, thumbs_dir, emit,
                        cancelled=None):
        emit("page_count", {"total": 2})
        return [pages_dir / "page_0001.png", pages_dir / "page_0002.png"]

    def fake_recognize_images(model, image_paths, emit, page_done,
                              cancelled=None, register_client=None,
                              langs=None):
        page_done(1, "done", "partial",
                  {"prompt_tokens": 5, "eval_tokens": 9, "total_ms": 300}, 300)
        raise ocr_service.OCRServiceError("model unreachable")

    monkeypatch.setattr(ocr_service, "cached_render", lambda *a, **k: None)
    monkeypatch.setattr(ocr_service, "render_pdf", fake_render_pdf)
    monkeypatch.setattr(ocr_service, "recognize_images", fake_recognize_images)

    worker._process(run_id)

    run = db.get_ocr_run(run_id)
    assert run["status"] == "error"
    assert run["error"] == "model unreachable"
    assert run["render_ms"] is not None
    assert run["total_ms"] is not None
    assert run["prompt_tokens"] == 5
    assert run["eval_tokens"] == 9

    doc = db.get_document(doc_id)
    assert doc["status"] == "error"
    assert doc["error"] == "model unreachable"
    assert doc["active_run_id"] == good_run
    assert doc["model"] == "tesseract"
    assert doc["dpi"] == 150
