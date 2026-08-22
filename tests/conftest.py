"""Pytest fixtures: point config.DB_PATH at a fresh temp file per test."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest

import config
import db


@pytest.fixture
def db_path(tmp_path, monkeypatch):
    """Point config.DB_PATH at an empty temp file; caller drives init_db()."""
    path = tmp_path / "documents.db"
    monkeypatch.setattr(config, "DB_PATH", path)
    db.reset_conn()
    yield path
    db.reset_conn()


@pytest.fixture
def fresh_db(db_path):
    """A migrated, empty v1 database ready for CRUD calls."""
    db.init_db()
    return db_path
