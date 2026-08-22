"""Phase 4 — document page tabs: GET /doc/<id> carries runs/stats in its
render context, and the new run/summary rating+notes, make-active, and
run-pages routes. Bare Flask app around the blueprint, matching
test_routes_runs.py's pattern — no worker thread."""

from __future__ import annotations

from pathlib import Path

import pytest
from flask import Flask, template_rendered

import config
import db
import routes
import worker

_TEMPLATES_DIR = str(Path(__file__).resolve().parent.parent / "templates")
_STATIC_DIR = str(Path(__file__).resolve().parent.parent / "static")


@pytest.fixture
def storage_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "STORAGE_DIR", tmp_path)
    return tmp_path


@pytest.fixture
def client(fresh_db, storage_dir, monkeypatch):
    monkeypatch.setattr(worker, "enqueue_run", lambda run_id: None)
    monkeypatch.setattr(worker, "enqueue_summary", lambda summary_id: None)
    flask_app = Flask(__name__, template_folder=_TEMPLATES_DIR,
                      static_folder=_STATIC_DIR)
    flask_app.register_blueprint(routes.bp)
    flask_app.testing = True
    with flask_app.test_client() as test_client:
        yield flask_app, test_client


def _json_post(test_client, url, payload=None):
    return test_client.post(
        url, json=payload or {},
        headers={"Accept": "application/json"},
    )


def _captured_context(flask_app, url, test_client):
    captured = {}

    def record(sender, template, context, **extra):
        captured.update(context)

    template_rendered.connect(record, flask_app)
    try:
        resp = test_client.get(url)
    finally:
        template_rendered.disconnect(record, flask_app)
    return resp, captured


def test_document_page_context_includes_runs_and_stats(client):
    flask_app, test_client = client
    doc_id = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    run_id = db.create_ocr_run_and_activate(
        doc_id, "tesseract", "tesseract", 150, "nor+eng")
    db.set_document_page_count(doc_id, 2)
    db.init_run_pages(run_id, 2)
    db.set_run_page(run_id, 1, "done", "hello")
    db.set_run_page(run_id, 2, "done", "world")
    db.finish_ocr_run(run_id, render_ms=1000, ocr_ms=4000, total_ms=5000)
    db.set_document_status(doc_id, "done")

    # A page image on disk so the footprint stats have something to sum.
    base = worker.doc_dir(doc_id)
    (base / "pages").mkdir(parents=True)
    (base / "pages" / "page_0001.png").write_bytes(b"x" * 500)
    (base / f"original.pdf").write_bytes(b"y" * 1000)

    resp, ctx = _captured_context(
        flask_app, f"/doc/{doc_id}", test_client)
    assert resp.status_code == 200
    assert "runs" in ctx
    assert [r["id"] for r in ctx["runs"]] == [run_id]
    assert "stats" in ctx
    stats = ctx["stats"]
    assert stats["runs_count"] == 1
    assert stats["summaries_count"] == 0
    assert stats["original_bytes"] == 1000
    assert stats["pages_bytes"] == 500
    assert stats["render_s_per_page"] == 0.5  # 1000ms / 2 pages
    assert stats["ocr_s_per_page"] == 2.0  # 4000ms / 2 pages

    # Tab anchors present in the rendered markup.
    html = resp.get_data(as_text=True)
    for anchor in ("#details", "#previews", "#text", "#ai"):
        assert anchor in html


def test_document_page_404_for_missing_doc(client):
    _, test_client = client
    resp = test_client.get("/doc/999999")
    assert resp.status_code == 404


def test_document_page_context_with_no_active_run(client):
    """finding 11: _document_stats()/the template's render/OCR-time
    branches must not crash for a document that has never had a
    successful run (active_run_id is None, page_count is None)."""
    flask_app, test_client = client
    doc_id = db.create_document("a.pdf", ".pdf", "tesseract", 150)

    resp, ctx = _captured_context(flask_app, f"/doc/{doc_id}", test_client)
    assert resp.status_code == 200
    stats = ctx["stats"]
    assert stats["runs_count"] == 0
    assert stats["render_ms"] is None
    assert stats["ocr_ms"] is None
    assert stats["render_s_per_page"] is None
    assert stats["ocr_s_per_page"] is None
    html = resp.get_data(as_text=True)
    assert 'id="stat-render-time">–' in html
    assert 'id="stat-ocr-time">–' in html


# --------------------------------------------------------------- ratings


def test_set_run_rating_persists(client):
    _, test_client = client
    doc_id = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    run_id = db.create_ocr_run_and_activate(
        doc_id, "tesseract", "tesseract", 150, "nor+eng")

    resp = _json_post(
        test_client, f"/doc/{doc_id}/run/{run_id}/rating", {"rating": 4})
    assert resp.status_code == 200
    assert resp.get_json()["rating"] == 4
    assert db.get_ocr_run(run_id)["rating"] == 4


def test_set_run_rating_rejects_out_of_range(client):
    _, test_client = client
    doc_id = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    run_id = db.create_ocr_run_and_activate(
        doc_id, "tesseract", "tesseract", 150, "nor+eng")

    resp = _json_post(
        test_client, f"/doc/{doc_id}/run/{run_id}/rating", {"rating": 9})
    assert resp.status_code == 400
    assert db.get_ocr_run(run_id)["rating"] is None


def test_set_run_rating_null_clears(client):
    _, test_client = client
    doc_id = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    run_id = db.create_ocr_run_and_activate(
        doc_id, "tesseract", "tesseract", 150, "nor+eng")
    db.set_run_rating(run_id, 3)

    resp = _json_post(
        test_client, f"/doc/{doc_id}/run/{run_id}/rating", {"rating": None})
    assert resp.status_code == 200
    assert db.get_ocr_run(run_id)["rating"] is None


def test_set_run_notes_persists(client):
    _, test_client = client
    doc_id = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    run_id = db.create_ocr_run_and_activate(
        doc_id, "tesseract", "tesseract", 150, "nor+eng")

    resp = _json_post(
        test_client, f"/doc/{doc_id}/run/{run_id}/notes",
        {"notes": "good but slow"})
    assert resp.status_code == 200
    assert db.get_ocr_run(run_id)["notes"] == "good but slow"


def test_set_run_notes_missing_key_is_400(client):
    """finding 13: a JSON body that never mentions "notes" at all is a
    client bug, not "clear the notes" — must 400, not silently no-op."""
    _, test_client = client
    doc_id = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    run_id = db.create_ocr_run_and_activate(
        doc_id, "tesseract", "tesseract", 150, "nor+eng")
    db.set_run_notes(run_id, "existing")

    resp = _json_post(test_client, f"/doc/{doc_id}/run/{run_id}/notes", {})
    assert resp.status_code == 400
    assert db.get_ocr_run(run_id)["notes"] == "existing"


def test_set_run_notes_explicit_null_clears(client):
    _, test_client = client
    doc_id = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    run_id = db.create_ocr_run_and_activate(
        doc_id, "tesseract", "tesseract", 150, "nor+eng")
    db.set_run_notes(run_id, "existing")

    resp = _json_post(
        test_client, f"/doc/{doc_id}/run/{run_id}/notes", {"notes": None})
    assert resp.status_code == 200
    assert db.get_ocr_run(run_id)["notes"] is None


def test_set_run_notes_truncated_server_side(client):
    """finding 13: the server enforces the 500-char cap regardless of
    the client's own maxlength, in case a caller bypasses it."""
    _, test_client = client
    doc_id = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    run_id = db.create_ocr_run_and_activate(
        doc_id, "tesseract", "tesseract", 150, "nor+eng")

    resp = _json_post(
        test_client, f"/doc/{doc_id}/run/{run_id}/notes",
        {"notes": "x" * 800})
    assert resp.status_code == 200
    saved = db.get_ocr_run(run_id)["notes"]
    assert len(saved) == 500


def test_set_summary_rating_and_notes(client):
    _, test_client = client
    doc_id = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    summary_id = db.create_summary(doc_id, "qwen3:1.7b", "profile", None)

    resp = _json_post(
        test_client, f"/doc/{doc_id}/summary/{summary_id}/rating",
        {"rating": 5})
    assert resp.status_code == 200
    assert db.get_summary(summary_id)["rating"] == 5

    resp = _json_post(
        test_client, f"/doc/{doc_id}/summary/{summary_id}/notes",
        {"notes": "concise"})
    assert resp.status_code == 200
    assert db.get_summary(summary_id)["notes"] == "concise"


def test_rating_route_404_for_run_of_another_doc(client):
    _, test_client = client
    doc1 = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    doc2 = db.create_document("b.pdf", ".pdf", "tesseract", 150)
    run_id = db.create_ocr_run_and_activate(
        doc1, "tesseract", "tesseract", 150, "nor+eng")

    resp = _json_post(
        test_client, f"/doc/{doc2}/run/{run_id}/rating", {"rating": 3})
    assert resp.status_code == 404


def test_summary_rating_404_for_summary_of_another_doc(client):
    """finding 11: the summary rating/notes routes need the same
    cross-document 404 coverage the run routes already had."""
    _, test_client = client
    doc1 = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    doc2 = db.create_document("b.pdf", ".pdf", "tesseract", 150)
    summary_id = db.create_summary(doc1, "qwen3:1.7b", "profile", None)

    resp = _json_post(
        test_client, f"/doc/{doc2}/summary/{summary_id}/rating",
        {"rating": 3})
    assert resp.status_code == 404


def test_summary_notes_404_for_summary_of_another_doc(client):
    _, test_client = client
    doc1 = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    doc2 = db.create_document("b.pdf", ".pdf", "tesseract", 150)
    summary_id = db.create_summary(doc1, "qwen3:1.7b", "profile", None)

    resp = _json_post(
        test_client, f"/doc/{doc2}/summary/{summary_id}/notes",
        {"notes": "x"})
    assert resp.status_code == 404


# ------------------------------------------------------------ make-active


def test_activate_run_switches_active_and_rewrites_result_md(client):
    _, test_client = client
    doc_id = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    worker.doc_dir(doc_id).mkdir(parents=True)
    run1 = db.create_ocr_run_and_activate(
        doc_id, "tesseract", "tesseract", 150, "nor+eng")
    db.set_document_page_count(doc_id, 1)
    db.init_run_pages(run1, 1)
    db.set_run_page(run1, 1, "done", "run1 text")
    db.finish_ocr_run(run1)
    db.set_document_status(doc_id, "done")

    run2 = db.create_ocr_run_and_activate(
        doc_id, "ollama", "qwen2.5vl:3b", 150, None)
    db.set_document_page_count(doc_id, 1)
    db.init_run_pages(run2, 1)
    db.set_run_page(run2, 1, "done", "run2 text")
    db.finish_ocr_run(run2)
    db.set_document_status(doc_id, "done")
    assert db.get_document(doc_id)["active_run_id"] == run2

    resp = _json_post(test_client, f"/doc/{doc_id}/run/{run1}/activate")
    assert resp.status_code == 200
    doc = db.get_document(doc_id)
    assert doc["active_run_id"] == run1
    assert doc["model"] == "tesseract"

    result_path = worker.doc_dir(doc_id) / "result.md"
    assert result_path.read_text(encoding="utf-8").strip() == "run1 text"


def test_activate_run_rejects_not_done(client):
    _, test_client = client
    doc_id = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    run_id = db.create_ocr_run_and_activate(
        doc_id, "tesseract", "tesseract", 150, "nor+eng")
    # run_id is still 'queued'

    resp = _json_post(test_client, f"/doc/{doc_id}/run/{run_id}/activate")
    assert resp.status_code == 409


def test_activate_run_404_for_run_of_another_doc(client):
    _, test_client = client
    doc1 = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    doc2 = db.create_document("b.pdf", ".pdf", "tesseract", 150)
    run_id = db.create_ocr_run_and_activate(
        doc1, "tesseract", "tesseract", 150, "nor+eng")
    db.finish_ocr_run(run_id)

    resp = _json_post(test_client, f"/doc/{doc2}/run/{run_id}/activate")
    assert resp.status_code == 404


@pytest.mark.parametrize("in_flight_status", ["queued", "rendering", "ocr"])
def test_activate_run_409_while_document_has_run_in_flight(client, in_flight_status):
    """finding 1: activating an older 'done' run while a newer run on the
    same document is queued/rendering/ocr must 409 — letting it through
    would flip documents.status back to 'done' out from under the worker
    that is still writing the in-flight run's pages, and the worker's own
    finish would then rewrite result.md from that run while
    active_run_id points at the one just activated instead."""
    _, test_client = client
    doc_id = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    worker.doc_dir(doc_id).mkdir(parents=True)
    run1 = db.create_ocr_run_and_activate(
        doc_id, "tesseract", "tesseract", 150, "nor+eng")
    db.set_document_page_count(doc_id, 1)
    db.init_run_pages(run1, 1)
    db.set_run_page(run1, 1, "done", "run1 text")
    db.finish_ocr_run(run1)
    db.set_document_status(doc_id, "done")

    run2 = db.create_ocr_run_and_activate(
        doc_id, "tesseract", "tesseract", 150, "nor+eng")
    if in_flight_status != "queued":
        db.set_run_status(run2, in_flight_status)
        db.set_document_status(doc_id, in_flight_status)

    resp = _json_post(test_client, f"/doc/{doc_id}/run/{run1}/activate")
    assert resp.status_code == 409
    doc = db.get_document(doc_id)
    assert doc["active_run_id"] == run2


# -------------------------------------------------------------- run pages


def test_run_pages_returns_pages_for_a_specific_run(client):
    _, test_client = client
    doc_id = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    run1 = db.create_ocr_run_and_activate(
        doc_id, "tesseract", "tesseract", 150, "nor+eng")
    db.set_document_page_count(doc_id, 2)
    db.init_run_pages(run1, 2)
    db.set_run_page(run1, 1, "done", "one")
    db.set_run_page(run1, 2, "empty", "")
    db.finish_ocr_run(run1)
    db.set_document_status(doc_id, "done")

    resp = test_client.get(
        f"/doc/{doc_id}/run/{run1}/pages",
        headers={"Accept": "application/json"})
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["run"]["id"] == run1
    assert [p["page_no"] for p in body["pages"]] == [1, 2]
    assert body["pages"][0]["text"] == "one"
    assert body["pages"][1]["status"] == "empty"


def test_page_text_route_carries_per_page_stats(client):
    """F3: GET /doc/<id>/page/<n>/text must serve prompt_tokens/eval_tokens
    /ms too, not just status/text — document.js's addPageText() needs them
    for the active run's own text view (not just the compare/pinned-run
    view, which already went through get_run_pages)."""
    _, test_client = client
    doc_id = db.create_document("a.pdf", ".pdf", "ollama", 150)
    run_id = db.create_ocr_run_and_activate(
        doc_id, "ollama", "qwen3:1.7b", 150, None)
    db.init_run_pages(run_id, 1)
    db.set_run_page(run_id, 1, "done", "hello",
                    prompt_tokens=10, eval_tokens=20, ms=500)

    resp = test_client.get(
        f"/doc/{doc_id}/page/1/text",
        headers={"Accept": "application/json"})
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["prompt_tokens"] == 10
    assert body["eval_tokens"] == 20
    assert body["ms"] == 500


def test_run_pages_404_for_run_of_another_doc(client):
    _, test_client = client
    doc1 = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    doc2 = db.create_document("b.pdf", ".pdf", "tesseract", 150)
    run_id = db.create_ocr_run_and_activate(
        doc1, "tesseract", "tesseract", 150, "nor+eng")

    resp = test_client.get(f"/doc/{doc2}/run/{run_id}/pages")
    assert resp.status_code == 404


# ------------------------------------------------------------ list runs


def test_list_runs_returns_all_runs_newest_first(client):
    _, test_client = client
    doc_id = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    run1 = db.create_ocr_run_and_activate(
        doc_id, "tesseract", "tesseract", 150, "nor+eng")
    db.finish_ocr_run(run1)
    db.set_document_status(doc_id, "done")
    run2 = db.create_ocr_run_and_activate(
        doc_id, "ollama", "qwen2.5vl:3b", 150, None)
    db.finish_ocr_run(run2)
    db.set_document_status(doc_id, "done")

    resp = test_client.get(f"/doc/{doc_id}/runs")
    assert resp.status_code == 200
    body = resp.get_json()
    ids = [r["id"] for r in body["runs"]]
    assert ids == [run2, run1]
    # finding 4: the client re-syncs its notion of the active run from
    # this field (e.g. after deleting the active run promotes another).
    assert body["active_run_id"] == run2


def test_list_runs_404_for_missing_doc(client):
    _, test_client = client
    resp = test_client.get("/doc/999999/runs")
    assert resp.status_code == 404
