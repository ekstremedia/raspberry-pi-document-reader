"""system_info.py: every reader degrades gracefully rather than raising,
and /api/system stays sane JSON even with vcgencmd (and everything else
that shells out) unavailable — the About page must still render on a
half-broken box.
"""

from __future__ import annotations

import pytest
from flask import Flask

import config
import db
import routes
import system_info


def _raise_missing_binary(*a, **k):
    raise FileNotFoundError("no such file or directory")


@pytest.fixture(autouse=True)
def _clear_immutable_caches():
    """tesseract_version()/git_revision() are @lru_cache'd at module
    level (finding 10) — never let one test's cached result (real or
    monkeypatched-missing) leak into the next."""
    system_info.tesseract_version.cache_clear()
    system_info.git_revision.cache_clear()
    yield
    system_info.tesseract_version.cache_clear()
    system_info.git_revision.cache_clear()


def test_soc_temperature_falls_back_to_thermal_zone_when_vcgencmd_missing(
        monkeypatch):
    monkeypatch.setattr(system_info.subprocess, "run", _raise_missing_binary)
    monkeypatch.setattr(
        system_info, "_read_text",
        lambda path: "48500" if "thermal_zone0" in str(path) else None,
    )
    assert system_info.soc_temperature_c() == 48.5


def test_soc_temperature_none_when_both_sources_missing(monkeypatch):
    monkeypatch.setattr(system_info.subprocess, "run", _raise_missing_binary)
    monkeypatch.setattr(system_info, "_read_text", lambda path: None)
    assert system_info.soc_temperature_c() is None


def test_throttle_flags_none_when_vcgencmd_missing(monkeypatch):
    monkeypatch.setattr(system_info.subprocess, "run", _raise_missing_binary)
    assert system_info.throttle_flags() is None


def test_throttle_flags_decodes_bitmask(monkeypatch):
    class FakeResult:
        returncode = 0
        stdout = "throttled=0x50005\n"

    monkeypatch.setattr(system_info.subprocess, "run",
                        lambda *a, **k: FakeResult())
    flags = system_info.throttle_flags()
    assert "under-voltage now" in flags
    assert "under-voltage has occurred" in flags
    assert "arm frequency capped now" not in flags


def test_throttle_flags_empty_list_when_nothing_set(monkeypatch):
    class FakeResult:
        returncode = 0
        stdout = "throttled=0x0\n"

    monkeypatch.setattr(system_info.subprocess, "run",
                        lambda *a, **k: FakeResult())
    assert system_info.throttle_flags() == []


def test_tesseract_version_none_when_binary_missing(monkeypatch):
    monkeypatch.setattr(system_info.subprocess, "run", _raise_missing_binary)
    assert system_info.tesseract_version() is None


def test_git_revision_falls_back_to_unknown_when_git_missing(monkeypatch):
    monkeypatch.setattr(system_info.subprocess, "run", _raise_missing_binary)
    assert system_info.git_revision() == "unknown"


def test_tesseract_version_and_git_revision_are_cached_after_first_call(
        monkeypatch):
    """finding 10: /api/system's 5s poll must not re-shell-out for either
    of these on every call — the second (and later) call reuses the
    first's result without touching subprocess.run again."""
    calls = []

    class FakeResult:
        returncode = 0
        stdout = "tesseract 5.5.0\n"

    def fake_run(cmd, **kw):
        calls.append(cmd)
        return FakeResult()

    monkeypatch.setattr(system_info.subprocess, "run", fake_run)

    first = system_info.tesseract_version()
    second = system_info.tesseract_version()
    assert first == second == "tesseract 5.5.0"
    assert len(calls) == 1

    first_rev = system_info.git_revision()
    second_rev = system_info.git_revision()
    assert first_rev == second_rev
    assert len(calls) == 2  # one tesseract call, one git call — no more


def test_ollama_health_degrades_when_unreachable(monkeypatch):
    class FailingClient:
        def __init__(self, **kw):
            raise ConnectionError("refused")

    monkeypatch.setattr(system_info.ollama, "Client", FailingClient)
    health = system_info.ollama_health("http://localhost:11434")
    assert health == {"version": None, "resident": []}


def test_memory_info_handles_empty_meminfo(monkeypatch):
    monkeypatch.setattr(system_info, "_parse_meminfo", lambda: {})
    mem = system_info.memory_info()
    assert mem["total_mb"] is None
    assert mem["swap_total_mb"] == 0


def test_disk_usage_none_on_missing_path(tmp_path):
    assert system_info.disk_usage(tmp_path / "does-not-exist" / "deeper") is None


def test_snapshot_is_sane_json_shape_with_vcgencmd_missing(monkeypatch):
    """The full snapshot() call, exercised the way /api/system uses it,
    with every subprocess call (vcgencmd included) failing as if the
    binaries were simply not on this box."""
    monkeypatch.setattr(system_info.subprocess, "run", _raise_missing_binary)

    class FailingOllamaClient:
        def __init__(self, **kw):
            raise ConnectionError("refused")

    monkeypatch.setattr(system_info.ollama, "Client", FailingOllamaClient)

    data = system_info.snapshot("http://localhost:11434")

    assert data["temperature_c"] is None or isinstance(data["temperature_c"], float)
    assert data["throttle_flags"] is None
    assert data["tesseract_version"] is None
    assert data["git_revision"] == "unknown"
    assert data["ollama"] == {"version": None, "resident": []}
    assert isinstance(data["cpu_count"], int)
    assert isinstance(data["hostname"], str)
    assert "memory" in data and isinstance(data["memory"], dict)
    assert "disk_root" in data


# ------------------------------------------------------------------ route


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


def test_api_system_route_returns_sane_json_with_vcgencmd_missing(
        client, monkeypatch):
    monkeypatch.setattr(system_info.subprocess, "run", _raise_missing_binary)

    class FailingOllamaClient:
        def __init__(self, **kw):
            raise ConnectionError("refused")

    monkeypatch.setattr(system_info.ollama, "Client", FailingOllamaClient)

    resp = client.get("/api/system")
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["throttle_flags"] is None
    assert body["ollama"] == {"version": None, "resident": []}
    assert isinstance(body["cpu_count"], int)


def test_about_page_returns_200(client):
    resp = client.get("/about")
    assert resp.status_code == 200
