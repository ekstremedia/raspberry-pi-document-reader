"""Settings routes (Phase 5): the POST /api/settings CRUD round-trip and
its validation, the Models section's delete guard, and the pull-name
whitelist. A blueprint-only Flask() app, mirroring test_jobs.py's
``client`` fixture (jobs.html/settings.html both need the real templates
directory, not one relative to this test file).
"""

from __future__ import annotations

import pytest
from flask import Flask

import config
import db
import ocr_service
import routes
import worker
from events import GLOBAL_CHANNEL, broker


@pytest.fixture(autouse=True)
def _reset_worker_state():
    """worker._queue/_pulls and the broker's GLOBAL_CHANNEL subscriber
    list are process-global — never leak a stub job or a forgotten
    subscription from one test into the next (mirrors test_jobs.py)."""
    import queue as queue_mod

    def drain():
        while True:
            try:
                worker._queue.get_nowait()
            except queue_mod.Empty:
                break
    drain()
    worker._pulls.clear()
    broker._subscribers.pop(GLOBAL_CHANNEL, None)
    ocr_service._capabilities_cache.clear()
    yield
    drain()
    worker._pulls.clear()
    broker._subscribers.pop(GLOBAL_CHANNEL, None)
    ocr_service._capabilities_cache.clear()


@pytest.fixture
def client(fresh_db):
    flask_app = Flask(
        __name__,
        template_folder=str(config.BASE_DIR / "templates"),
        static_folder=str(config.BASE_DIR / "static"),
    )
    flask_app.register_blueprint(routes.bp)
    flask_app.testing = True
    with flask_app.test_client() as test_client:
        yield test_client


# ------------------------------------------------------------- CRUD round-trip


def test_settings_page_returns_200(client, monkeypatch):
    # Renders the language checkboxes from real ``tesseract --list-langs``
    # output by default — monkeypatched here (finding 17) so this test
    # doesn't depend on Tesseract actually being installed on whatever
    # box runs the suite.
    monkeypatch.setattr(ocr_service, "tesseract_list_langs",
                        lambda: ["eng", "nor"])
    resp = client.get("/settings")
    assert resp.status_code == 200


def test_post_settings_default_dpi_round_trips(client):
    resp = client.post("/api/settings", json={"default_dpi": 300})
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["ok"] is True
    assert body["settings"]["default_dpi"] == 300
    assert db.effective_default_dpi() == 300

    # And it shows up on the upload page's default without a restart.
    resp = client.get("/")
    assert b'value="300" selected' in resp.data


def test_post_settings_rejects_dpi_not_in_options(client):
    resp = client.post("/api/settings", json={"default_dpi": 999})
    assert resp.status_code == 400
    assert db.effective_default_dpi() == config.DEFAULT_DPI


def test_post_settings_ollama_url_round_trips(client):
    resp = client.post("/api/settings",
                       json={"ollama_url": "http://example.local:11434"})
    assert resp.status_code == 200
    assert db.effective_ollama_url() == "http://example.local:11434"


def test_post_settings_ollama_url_change_clears_capabilities_cache(client):
    """finding 12: every cached capability may describe a model on the
    *old* host — changing ollama_url must clear the whole cache, not
    just leave stale entries around."""
    ocr_service._capabilities_cache["qwen3:1.7b"] = ["thinking"]
    ocr_service._capabilities_cache["gemma3:4b"] = ["vision"]

    client.post("/api/settings",
               json={"ollama_url": "http://example.local:11434"})

    assert ocr_service._capabilities_cache == {}


def test_post_settings_other_keys_do_not_clear_capabilities_cache(client):
    ocr_service._capabilities_cache["qwen3:1.7b"] = ["thinking"]
    client.post("/api/settings", json={"default_dpi": 300})
    assert ocr_service._capabilities_cache == {"qwen3:1.7b": ["thinking"]}


def test_post_settings_rejects_invalid_url(client):
    resp = client.post("/api/settings", json={"ollama_url": "not-a-url"})
    assert resp.status_code == 400
    assert db.effective_ollama_url() == config.OLLAMA_URL


def test_post_settings_default_model_round_trips(client):
    resp = client.post("/api/settings", json={"default_model": "qwen3:1.7b"})
    assert resp.status_code == 200
    assert db.effective_default_model() == "qwen3:1.7b"


def test_post_settings_rejects_invalid_model_name(client):
    resp = client.post("/api/settings", json={"default_model": "; rm -rf /"})
    assert resp.status_code == 400
    assert db.effective_default_model() == config.DEFAULT_MODEL


def test_post_settings_tesseract_langs_round_trips_as_list(client, monkeypatch):
    monkeypatch.setattr(ocr_service, "tesseract_list_langs",
                        lambda: ["eng", "nor", "fra"])
    resp = client.post("/api/settings",
                       json={"tesseract_langs": ["eng", "fra"]})
    assert resp.status_code == 200
    assert db.effective_tesseract_langs() == "eng+fra"


def test_post_settings_rejects_unknown_tesseract_lang(client, monkeypatch):
    monkeypatch.setattr(ocr_service, "tesseract_list_langs",
                        lambda: ["eng", "nor"])
    resp = client.post("/api/settings", json={"tesseract_langs": ["klingon"]})
    assert resp.status_code == 400


def test_post_settings_default_output_language_round_trips(client):
    resp = client.post("/api/settings",
                       json={"default_output_language": "Norwegian"})
    assert resp.status_code == 200
    assert db.effective_default_output_language() == "Norwegian"

    # Blank clears it back to None, not the literal empty string.
    resp = client.post("/api/settings", json={"default_output_language": ""})
    assert resp.status_code == 200
    assert db.effective_default_output_language() is None


def test_post_settings_rejects_output_language_not_in_curated_list(client):
    """F4: default_output_language is a free-text setting stored
    unvalidated, but summarize() only accepts config.SUMMARY_OUTPUT_
    LANGUAGES — a value outside that list must 400 here too, or a bad
    Settings value would only surface later as a 400 on every summary."""
    resp = client.post("/api/settings",
                       json={"default_output_language": "Klingon"})
    assert resp.status_code == 400
    assert db.effective_default_output_language() is None


def test_settings_page_renders_output_language_select(client, monkeypatch):
    monkeypatch.setattr(ocr_service, "tesseract_list_langs",
                        lambda: ["eng", "nor"])
    resp = client.get("/settings")
    html = resp.get_data(as_text=True)
    assert 'value="" selected>Same as document</option>' in html
    for lang in config.SUMMARY_OUTPUT_LANGUAGES:
        assert f'<option value="{lang}"' in html


def test_post_settings_rejects_unknown_key(client):
    resp = client.post("/api/settings", json={"nonsense_key": "x"})
    assert resp.status_code == 400
    assert "nonsense_key" in resp.get_json()["error"]


def test_post_settings_rejects_non_object_body(client):
    resp = client.post("/api/settings", json=["not", "a", "dict"])
    assert resp.status_code == 400


def test_post_settings_partial_update_leaves_other_keys_untouched(client):
    client.post("/api/settings", json={"default_dpi": 300})
    client.post("/api/settings", json={"default_model": "qwen3:1.7b"})
    assert db.effective_default_dpi() == 300
    assert db.effective_default_model() == "qwen3:1.7b"


# --------------------------------------------------------------- pull naming


def test_pull_route_rejects_invalid_model_name(client):
    resp = client.post("/api/settings/models/pull", json={"model": "-x"})
    assert resp.status_code == 400

    resp = client.post("/api/settings/models/pull", json={"model": ""})
    assert resp.status_code == 400

    resp = client.post("/api/settings/models/pull",
                       json={"model": "$(rm -rf /)"})
    assert resp.status_code == 400


def test_pull_route_enqueues_a_valid_model(client):
    resp = client.post("/api/settings/models/pull",
                       json={"model": "qwen3:0.6b"})
    assert resp.status_code == 202
    assert worker.pull_status("qwen3:0.6b")["status"] == "queued"


def test_pull_route_rejects_duplicate_in_flight_pull(client):
    client.post("/api/settings/models/pull", json={"model": "qwen3:0.6b"})
    resp = client.post("/api/settings/models/pull",
                       json={"model": "qwen3:0.6b"})
    assert resp.status_code == 409


# ----------------------------------------------------------------- pull stop


def test_stop_pull_404s_for_a_model_with_no_pull(client):
    """finding 8: an arbitrary/never-pulled model name must 404, not
    silently succeed and grow worker._cancelled forever."""
    resp = client.post("/api/settings/models/qwen3:0.6b/pull/stop")
    assert resp.status_code == 404
    assert worker.pull_status("qwen3:0.6b") is None


def test_stop_pull_404s_for_an_invalid_model_name(client):
    resp = client.post("/api/settings/models/bad;model/pull/stop")
    assert resp.status_code == 404


def test_stop_pull_marks_a_queued_pull_cancelled(client):
    client.post("/api/settings/models/pull", json={"model": "qwen3:0.6b"})
    resp = client.post("/api/settings/models/qwen3:0.6b/pull/stop")
    assert resp.status_code == 200
    assert worker.pull_status("qwen3:0.6b")["status"] == "cancelled"


def test_stop_pull_accepts_a_slashed_namespaced_model_name(client):
    """finding 17: the stop route's <path:model> must round-trip a
    namespaced name the same way the delete route does."""
    client.post("/api/settings/models/pull",
               json={"model": "someuser/mymodel:latest"})
    resp = client.post(
        "/api/settings/models/someuser/mymodel:latest/pull/stop")
    assert resp.status_code == 200
    assert worker.pull_status("someuser/mymodel:latest")["status"] == "cancelled"


# --------------------------------------------------------------- delete guard


def test_delete_model_refuses_while_queued_ocr_run_references_it(client):
    doc_id = db.create_document("a.pdf", ".pdf", "qwen3:1.7b", 150)
    db.create_ocr_run_and_activate(doc_id, "ollama", "qwen3:1.7b", 150, None)

    resp = client.post("/api/settings/models/qwen3:1.7b/delete")
    assert resp.status_code == 409
    assert "qwen3:1.7b" in resp.get_json()["error"]


def test_delete_model_refuses_while_running_summary_references_it(client):
    doc_id = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    summary_id = db.create_summary(doc_id, "qwen3:1.7b", "profile", None)
    db.set_summary_running(summary_id, "1", 10)

    resp = client.post("/api/settings/models/qwen3:1.7b/delete")
    assert resp.status_code == 409


def test_delete_model_refuses_while_mid_pull(client):
    client.post("/api/settings/models/pull", json={"model": "qwen3:0.6b"})
    resp = client.post("/api/settings/models/qwen3:0.6b/delete")
    assert resp.status_code == 409
    assert "pulled" in resp.get_json()["error"]


def test_delete_model_refuses_when_it_is_the_default_model(client):
    """finding 7: deleting the model the upload form currently defaults
    to must be refused with a clear reason, not left to fail confusingly
    on the next upload."""
    client.post("/api/settings", json={"default_model": "qwen3:1.7b"})

    resp = client.post("/api/settings/models/qwen3:1.7b/delete")
    assert resp.status_code == 409
    body = resp.get_json()
    assert "default" in body["error"].lower()
    assert "qwen3:1.7b" in body["error"]


def test_delete_model_accepts_a_slashed_namespaced_model_name(client, monkeypatch):
    """finding 17: <path:model> must carry a namespaced name
    ("user/model:tag") through to ollama.delete() unmangled."""
    deleted = []

    class FakeOllamaClient:
        def __init__(self, **kw):
            pass

        def delete(self, model):
            deleted.append(model)

    monkeypatch.setattr(routes.ollama, "Client", FakeOllamaClient)

    resp = client.post("/api/settings/models/someuser/mymodel:latest/delete")
    assert resp.status_code == 200
    assert deleted == ["someuser/mymodel:latest"]


def test_delete_model_succeeds_when_unused(client, monkeypatch):
    deleted = []

    class FakeOllamaClient:
        def __init__(self, **kw):
            pass

        def delete(self, model):
            deleted.append(model)

    monkeypatch.setattr(routes.ollama, "Client", FakeOllamaClient)
    ocr_service._capabilities_cache["qwen3:1.7b"] = ["completion"]

    resp = client.post("/api/settings/models/qwen3:1.7b/delete")
    assert resp.status_code == 200
    assert deleted == ["qwen3:1.7b"]
    assert "qwen3:1.7b" not in ocr_service._capabilities_cache


def test_delete_model_reports_ollama_failure_as_502(client, monkeypatch):
    class FailingClient:
        def __init__(self, **kw):
            pass

        def delete(self, model):
            raise RuntimeError("model not found")

    monkeypatch.setattr(routes.ollama, "Client", FailingClient)
    resp = client.post("/api/settings/models/qwen3:1.7b/delete")
    assert resp.status_code == 502


# ------------------------------------------------------------- models list


def test_settings_models_list_success(client, monkeypatch):
    monkeypatch.setattr(
        ocr_service, "list_models_detailed",
        lambda url: [{"id": "qwen3:1.7b", "size_bytes": 100, "vision": False,
                      "thinking": True, "resident": False, "expires_at": None}],
    )
    resp = client.get("/api/settings/models")
    assert resp.status_code == 200
    assert resp.get_json()["models"][0]["id"] == "qwen3:1.7b"


def test_settings_models_list_502_on_ollama_failure(client, monkeypatch):
    def fail(url):
        raise ocr_service.OCRServiceError("Could not fetch models from x: boom")

    monkeypatch.setattr(ocr_service, "list_models_detailed", fail)
    resp = client.get("/api/settings/models")
    assert resp.status_code == 502
    assert resp.get_json()["models"] == []


# ------------------------------------------------------------------ unload


def test_unload_models_now_route(client, monkeypatch):
    unloaded_calls = []

    def fake_unload_all(cl):
        unloaded_calls.append(cl)
        return ["llama3.2:3b"]

    monkeypatch.setattr(ocr_service, "unload_all", fake_unload_all)
    monkeypatch.setattr(routes.ollama, "Client", lambda **kw: object())

    resp = client.post("/api/settings/models/unload")
    assert resp.status_code == 200
    assert resp.get_json()["unloaded"] == ["llama3.2:3b"]
    assert len(unloaded_calls) == 1


# --------------------------------------------------------- ollama test route


def test_test_ollama_connection_reports_version(client, monkeypatch):
    class FakeResponse:
        status_code = 200

        def json(self):
            return {"version": "0.5.1"}

    class FakeHTTPX:
        def get(self, path):
            return FakeResponse()

    class FakeOllamaClient:
        def __init__(self, **kw):
            self._client = FakeHTTPX()

    monkeypatch.setattr(routes.ollama, "Client", FakeOllamaClient)
    resp = client.post("/api/settings/ollama/test",
                       json={"url": "http://localhost:11434"})
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["ok"] is True
    assert body["version"] == "0.5.1"


def test_test_ollama_connection_reports_failure(client, monkeypatch):
    class FailingOllamaClient:
        def __init__(self, **kw):
            raise ConnectionError("refused")

    monkeypatch.setattr(routes.ollama, "Client", FailingOllamaClient)
    resp = client.post("/api/settings/ollama/test",
                       json={"url": "http://localhost:11434"})
    assert resp.status_code == 502
    assert resp.get_json()["ok"] is False


def test_test_ollama_connection_uses_the_candidate_url_not_the_saved_setting(
        client, monkeypatch):
    """finding 17: 'test connection' must probe the URL the user just
    typed into the form, not silently fall back to whatever is already
    saved — otherwise the button can never actually validate a change
    before it's saved."""
    client.post("/api/settings", json={"ollama_url": "http://saved:11434"})

    seen_hosts = []

    class FakeResponse:
        status_code = 200

        def json(self):
            return {"version": "0.5.1"}

    class FakeHTTPX:
        def get(self, path):
            return FakeResponse()

    class FakeOllamaClient:
        def __init__(self, host=None, **kw):
            seen_hosts.append(host)
            self._client = FakeHTTPX()

    monkeypatch.setattr(routes.ollama, "Client", FakeOllamaClient)
    resp = client.post("/api/settings/ollama/test",
                       json={"url": "http://candidate:11434"})
    assert resp.status_code == 200
    assert seen_hosts == ["http://candidate:11434"]
