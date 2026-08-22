"""settings key/value store: get/set and the effective_*() fallback layer."""

from __future__ import annotations

import config
import db


def test_get_setting_missing_returns_default(fresh_db):
    assert db.get_setting("nope") is None
    assert db.get_setting("nope", "fallback") == "fallback"


def test_set_then_get_setting(fresh_db):
    db.set_setting("ollama_url", "http://example:1234")
    assert db.get_setting("ollama_url") == "http://example:1234"


def test_set_setting_upserts(fresh_db):
    db.set_setting("default_model", "a")
    db.set_setting("default_model", "b")
    assert db.get_setting("default_model") == "b"


def test_effective_falls_back_to_config(fresh_db):
    assert db.effective_ollama_url() == config.OLLAMA_URL
    assert db.effective_default_dpi() == config.DEFAULT_DPI
    assert db.effective_default_model() == config.DEFAULT_MODEL
    assert db.effective_tesseract_langs() == config.TESSERACT_LANGS
    assert db.effective_default_output_language() is None
    assert db.effective_queue_paused() is False


def test_effective_prefers_stored_override(fresh_db):
    db.set_setting("default_dpi", "300")
    assert db.effective_default_dpi() == 300

    db.set_setting("queue_paused", "true")
    assert db.effective_queue_paused() is True

    db.set_setting("queue_paused", "0")
    assert db.effective_queue_paused() is False
