"""POST /doc/<id>/summarize: output_language validation and the
Translate-preset-needs-a-language rejection (Phase 6). Uses a bare Flask
app around the blueprint, same pattern as test_routes_runs.py — never
app.create_app()/worker.start_worker(), so no worker thread starts;
worker.enqueue_summary is monkeypatched to a recorder instead."""

from __future__ import annotations

import pytest
from flask import Flask

import db
import routes
import worker


@pytest.fixture
def client(fresh_db, monkeypatch):
    enqueued = []
    monkeypatch.setattr(
        worker, "enqueue_summary", lambda summary_id: enqueued.append(summary_id))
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


def _doc_with_text(doc_id=None):
    doc_id = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    run_id = db.create_ocr_run_and_activate(
        doc_id, "tesseract", "tesseract", 150, "nor+eng")
    db.set_page_count(doc_id, 1)
    db.set_page_text(doc_id, 1, "done", "some recognized text")
    db.finish_ocr_run(run_id, total_ms=100)
    db.set_document_status(doc_id, "done")
    return doc_id, run_id


def test_summarize_stores_output_language_and_source_run(client):
    test_client, enqueued = client
    doc_id, run_id = _doc_with_text()

    resp = _json_post(test_client, f"/doc/{doc_id}/summarize",
                      {"model": "qwen3:1.7b", "preset": "profile",
                       "output_language": "English"})
    assert resp.status_code == 201
    summary_id = resp.get_json()["summary"]["id"]
    assert enqueued == [summary_id]

    row = db.get_summary(summary_id)
    assert row["output_language"] == "English"
    assert row["source_run_id"] == run_id


def test_summarize_same_language_stores_none(client):
    test_client, _ = client
    doc_id, _ = _doc_with_text()

    resp = _json_post(test_client, f"/doc/{doc_id}/summarize",
                      {"model": "qwen3:1.7b", "preset": "profile"})
    assert resp.status_code == 201
    row = db.get_summary(resp.get_json()["summary"]["id"])
    assert row["output_language"] is None


def test_summarize_rejects_unknown_output_language(client):
    test_client, enqueued = client
    doc_id, _ = _doc_with_text()

    resp = _json_post(test_client, f"/doc/{doc_id}/summarize",
                      {"model": "qwen3:1.7b", "preset": "profile",
                       "output_language": "Klingon"})
    assert resp.status_code == 400
    assert "error" in resp.get_json()
    assert enqueued == []


def test_summarize_translate_preset_without_language_is_rejected(client):
    test_client, enqueued = client
    doc_id, _ = _doc_with_text()

    resp = _json_post(test_client, f"/doc/{doc_id}/summarize",
                      {"model": "qwen3:1.7b", "preset": "translate"})
    assert resp.status_code == 400
    body = resp.get_json()
    assert "error" in body
    assert enqueued == []


def test_summarize_translate_preset_with_language_is_accepted(client):
    test_client, enqueued = client
    doc_id, _ = _doc_with_text()

    resp = _json_post(test_client, f"/doc/{doc_id}/summarize",
                      {"model": "qwen3:1.7b", "preset": "translate",
                       "output_language": "Norwegian"})
    assert resp.status_code == 201
    summary_id = resp.get_json()["summary"]["id"]
    assert enqueued == [summary_id]
    assert db.get_summary(summary_id)["output_language"] == "Norwegian"
