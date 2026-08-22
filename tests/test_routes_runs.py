"""POST /doc/<id>/runs: the new-run endpoint that replaces the old
destructive retry. Uses a bare Flask app around the blueprint — never
``app.create_app()``/``worker.start_worker()`` — so no worker thread ever
starts; ``worker.enqueue_run`` is monkeypatched to a recorder instead."""

from __future__ import annotations

import pytest
from flask import Flask

import db
import routes
import worker


@pytest.fixture
def client(fresh_db, monkeypatch):
    enqueued = []
    monkeypatch.setattr(worker, "enqueue_run", lambda run_id: enqueued.append(run_id))
    flask_app = Flask(__name__)
    flask_app.register_blueprint(routes.bp)
    flask_app.testing = True
    with flask_app.test_client() as test_client:
        yield test_client, enqueued


def _json_post(test_client, url, payload):
    return test_client.post(
        url, json=payload,
        headers={"Accept": "application/json"},
    )


def test_new_run_creates_run_and_enqueues_without_touching_prior_run(client):
    test_client, enqueued = client
    doc_id = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    run1 = db.create_ocr_run_and_activate(
        doc_id, "tesseract", "tesseract", 150, "nor+eng")
    db.set_page_count(doc_id, 1)
    db.set_page_text(doc_id, 1, "done", "first run text")
    db.finish_ocr_run(run1, total_ms=100)
    db.set_document_status(doc_id, "done")

    resp = _json_post(test_client, f"/doc/{doc_id}/runs",
                      {"model": "qwen3:1.7b"})
    assert resp.status_code == 201
    body = resp.get_json()
    run2_id = body["run"]["id"]
    assert run2_id != run1
    assert enqueued == [run2_id]

    run1_row = db.get_ocr_run(run1)
    assert run1_row["status"] == "done"
    old_page = db.get_conn().execute(
        "SELECT text FROM run_pages WHERE run_id = ? AND page_no = 1",
        (run1,),
    ).fetchone()
    assert old_page["text"] == "first run text"

    doc = db.get_document(doc_id)
    assert doc["active_run_id"] == run2_id
    assert doc["status"] == "queued"
    assert doc["model"] == "qwen3:1.7b"

    run2_row = db.get_ocr_run(run2_id)
    assert run2_row["engine"] == "ollama"
    assert run2_row["status"] == "queued"


def test_new_run_defaults_model_and_dpi_from_document(client):
    test_client, enqueued = client
    doc_id = db.create_document("a.pdf", ".pdf", "tesseract", 200)
    db.create_ocr_run_and_activate(doc_id, "tesseract", "tesseract", 200, "nor+eng")
    db.set_document_status(doc_id, "error", "boom")

    resp = _json_post(test_client, f"/doc/{doc_id}/runs", {})
    assert resp.status_code == 201
    run = resp.get_json()["run"]
    assert run["model"] == "tesseract"
    assert run["dpi"] == 200
    assert enqueued == [run["id"]]


def test_new_run_rejects_while_still_processing(client):
    test_client, _ = client
    doc_id = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    db.create_ocr_run_and_activate(doc_id, "tesseract", "tesseract", 150, "nor+eng")
    db.set_document_status(doc_id, "ocr")

    resp = _json_post(test_client, f"/doc/{doc_id}/runs", {"model": "tesseract"})
    assert resp.status_code == 409


def test_old_retry_endpoint_is_gone(client):
    test_client, _ = client
    doc_id = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    resp = test_client.post(f"/doc/{doc_id}/retry", data={})
    assert resp.status_code == 404


def test_new_run_rejects_while_still_processing_returns_json_body(client):
    """finding 13: a JSON caller must get a JSON error body, not
    abort()'s HTML page, following upload()'s _wants_json() convention."""
    test_client, _ = client
    doc_id = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    db.create_ocr_run_and_activate(doc_id, "tesseract", "tesseract", 150, "nor+eng")
    db.set_document_status(doc_id, "ocr")

    resp = _json_post(test_client, f"/doc/{doc_id}/runs", {"model": "tesseract"})
    assert resp.status_code == 409
    assert resp.is_json
    assert "error" in resp.get_json()


def test_new_run_concurrent_double_post_only_one_wins(client):
    """finding 1(a) at the route layer: once the first request has moved
    the document off done/error, a second one must 409, not silently
    create a second 'queued' run for the worker to pick up."""
    test_client, enqueued = client
    doc_id = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    db.create_ocr_run_and_activate(doc_id, "tesseract", "tesseract", 150, "nor+eng")
    db.set_document_status(doc_id, "done")

    first = _json_post(test_client, f"/doc/{doc_id}/runs", {"model": "tesseract"})
    assert first.status_code == 201

    second = _json_post(test_client, f"/doc/{doc_id}/runs", {"model": "tesseract"})
    assert second.status_code == 409
    assert len(enqueued) == 1
    assert len(db.list_ocr_runs(doc_id)) == 2  # original + the one winner


def test_new_run_rejects_invalid_langs_falls_back_to_default(client):
    """finding 9: langs reaches `tesseract -l <value>` argv; a value
    outside the whitelist must fall back to the effective default rather
    than being passed through."""
    test_client, _ = client
    doc_id = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    db.create_ocr_run_and_activate(doc_id, "tesseract", "tesseract", 150, "nor+eng")
    db.set_document_status(doc_id, "done")

    resp = _json_post(test_client, f"/doc/{doc_id}/runs",
                      {"model": "tesseract", "langs": "nor; rm -rf /"})
    assert resp.status_code == 201
    run = db.get_ocr_run(resp.get_json()["run"]["id"])
    assert run["langs"] == db.effective_tesseract_langs()


def test_new_run_accepts_valid_langs(client):
    test_client, _ = client
    doc_id = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    db.create_ocr_run_and_activate(doc_id, "tesseract", "tesseract", 150, "nor+eng")
    db.set_document_status(doc_id, "done")

    resp = _json_post(test_client, f"/doc/{doc_id}/runs",
                      {"model": "tesseract", "langs": "eng"})
    assert resp.status_code == 201
    run = db.get_ocr_run(resp.get_json()["run"]["id"])
    assert run["langs"] == "eng"


def test_stop_queued_run_yields_cancelled_status(client):
    """finding 6(b): a Stop on a still-queued run must mark the *run*
    'cancelled' (not 'error') while the document mirrors 'error' in
    today's vocabulary."""
    test_client, _ = client
    doc_id = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    run_id = db.create_ocr_run_and_activate(
        doc_id, "tesseract", "tesseract", 150, "nor+eng")

    resp = test_client.post(f"/doc/{doc_id}/stop")
    assert resp.status_code in (200, 303)

    run = db.get_ocr_run(run_id)
    assert run["status"] == "cancelled"
    assert run["error"] == "Stopped by user"
    doc = db.get_document(doc_id)
    assert doc["status"] == "error"
    assert doc["error"] == "Stopped by user"


def test_stop_queued_run_reactivates_prior_good_run(client):
    """finding 2 at the stop() call site: stopping a queued re-run must
    not strand active_run_id on a run that produced nothing, hiding an
    earlier successful result."""
    test_client, _ = client
    doc_id = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    good_run = db.create_ocr_run_and_activate(
        doc_id, "tesseract", "tesseract", 150, "nor+eng")
    db.set_page_count(doc_id, 1)
    db.set_page_text(doc_id, 1, "done", "good text")
    db.finish_ocr_run(good_run)
    db.set_document_status(doc_id, "done")

    new_run_id = db.create_ocr_run_and_activate(
        doc_id, "tesseract", "tesseract", 150, "nor+eng")
    assert db.get_document(doc_id)["active_run_id"] == new_run_id

    resp = test_client.post(f"/doc/{doc_id}/stop")
    assert resp.status_code in (200, 303)

    doc = db.get_document(doc_id)
    assert doc["active_run_id"] == good_run
    page = db.get_page(doc_id, 1)
    assert page["text"] == "good text"
