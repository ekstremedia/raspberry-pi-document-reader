"""worker's "pull" job kind (Phase 5): the in-process registry state
machine (queued -> running -> done/error/cancelled), throttled progress
on the global channel, and the capabilities-cache invalidation after a
successful pull. Driven directly against worker._process_pull(), same
pattern as test_worker_process.py's _process()/_process_summary() tests
— no real thread, no real Ollama.
"""

from __future__ import annotations

import queue as queue_mod

import pytest

import config
import ocr_service
import worker
from events import GLOBAL_CHANNEL, broker


class FakeChunk:
    def __init__(self, status="", completed=None, total=None):
        self.status = status
        self.completed = completed
        self.total = total


class _FakeHTTPX:
    def close(self):
        pass


class FakeClient:
    def __init__(self, chunks):
        self._chunks = chunks
        self._client = _FakeHTTPX()

    def pull(self, model, stream=True):
        return iter(self._chunks)


class BoomClient:
    def __init__(self, message="network unreachable"):
        self._message = message
        self._client = _FakeHTTPX()

    def pull(self, model, stream=True):
        raise RuntimeError(self._message)


@pytest.fixture(autouse=True)
def _reset_pull_registry():
    """worker._pulls/_queue/_cancelled are process-global — never leak
    one test's pull state, queued item, or cancel flag into the next."""
    def drain():
        while True:
            try:
                worker._queue.get_nowait()
            except queue_mod.Empty:
                break
    worker._pulls.clear()
    drain()
    worker._cancelled.clear()
    worker._active_clients.clear()
    yield
    worker._pulls.clear()
    drain()
    worker._cancelled.clear()
    worker._active_clients.clear()


def test_enqueue_pull_registers_queued_entry(fresh_db):
    worker.enqueue_pull("qwen3:0.6b")
    entry = worker.pull_status("qwen3:0.6b")
    assert entry == {
        "kind": "pull", "id": "qwen3:0.6b", "model": "qwen3:0.6b",
        "status": "queued", "message": None, "completed": 0, "total": 0,
        "error": None, "finished_at": None,
    }
    assert worker._queue.get_nowait() == ("pull", "qwen3:0.6b")


def test_enqueue_pull_rejects_duplicate_while_in_flight(fresh_db):
    worker.enqueue_pull("qwen3:0.6b")
    with pytest.raises(ValueError):
        worker.enqueue_pull("qwen3:0.6b")


def test_enqueue_pull_allows_requeue_after_previous_attempt_finished(fresh_db):
    worker.enqueue_pull("qwen3:0.6b")
    worker._pulls["qwen3:0.6b"]["status"] = "error"
    worker.enqueue_pull("qwen3:0.6b")  # must not raise
    assert worker.pull_status("qwen3:0.6b")["status"] == "queued"


def test_process_pull_success_updates_registry_and_invalidates_cache(
        fresh_db, monkeypatch):
    chunks = [
        FakeChunk("pulling manifest"),
        FakeChunk("downloading", completed=50, total=100),
        FakeChunk("downloading", completed=100, total=100),
        FakeChunk("success"),
    ]
    fake_client = FakeClient(chunks)
    monkeypatch.setattr(worker.ollama, "Client", lambda **kw: fake_client)
    ocr_service._capabilities_cache["qwen3:0.6b"] = ["vision"]

    worker.enqueue_pull("qwen3:0.6b")
    worker._process_pull("qwen3:0.6b")

    entry = worker.pull_status("qwen3:0.6b")
    assert entry["status"] == "done"
    assert "qwen3:0.6b" not in ocr_service._capabilities_cache


class ResidentTrackingClient:
    """Reports one resident model via ps(), tracks generate(keep_alive=0)
    eviction calls and pull() — for F8: a pull must evict any resident
    model before its download stream starts, not just before OCR/summary
    requests."""
    _client = _FakeHTTPX()

    def __init__(self, chunks, resident):
        self._chunks = chunks
        self._resident = resident
        self.evicted = []
        self.ps_called_before_pull = None

    class _Model:
        def __init__(self, name):
            self.model = name

    class _Ps:
        def __init__(self, models):
            self.models = models

    def ps(self):
        return self._Ps([self._Model(n) for n in self._resident])

    def generate(self, model, prompt, keep_alive):
        self.evicted.append(model)

    def pull(self, model, stream=True):
        # By the time pull() is called, unload_other_models() must
        # already have evicted the resident model — proves ordering,
        # not just that eviction happened at some point (F8).
        self.ps_called_before_pull = list(self.evicted)
        return iter(self._chunks)


def test_process_pull_evicts_resident_model_before_starting_stream(
        fresh_db, monkeypatch):
    fake_client = ResidentTrackingClient(
        [FakeChunk("success")], resident=["glm-ocr:q8_0"])
    monkeypatch.setattr(worker.ollama, "Client", lambda **kw: fake_client)

    worker.enqueue_pull("qwen3:0.6b")
    worker._process_pull("qwen3:0.6b")

    assert fake_client.evicted == ["glm-ocr:q8_0"]
    # Ordering: eviction happened before pull()'s first chunk was
    # requested, not interleaved with or after the download.
    assert fake_client.ps_called_before_pull == ["glm-ocr:q8_0"]
    assert worker.pull_status("qwen3:0.6b")["status"] == "done"


def test_process_pull_publishes_progress_and_done_on_global_channel(
        fresh_db, monkeypatch):
    chunks = [
        FakeChunk("downloading", completed=10, total=100),
        FakeChunk("downloading", completed=100, total=100),
    ]
    fake_client = FakeClient(chunks)
    monkeypatch.setattr(worker.ollama, "Client", lambda **kw: fake_client)

    worker.enqueue_pull("qwen3:0.6b")
    q = broker.subscribe(GLOBAL_CHANNEL)
    try:
        worker._process_pull("qwen3:0.6b")
        seen = []
        while True:
            try:
                seen.append(q.get_nowait())
            except queue_mod.Empty:
                break
        progress = [p for k, p in seen if k == "job_progress"]
        assert progress  # at least one throttled update was published
        for p in progress:
            assert p["kind"] == "pull"
            assert p["id"] == "qwen3:0.6b"
        assert progress[-1]["status"] == "done"
    finally:
        broker.unsubscribe(GLOBAL_CHANNEL, q)


def test_process_pull_error_path_sets_registry_error_and_publishes(
        fresh_db, monkeypatch):
    monkeypatch.setattr(
        worker.ollama, "Client",
        lambda **kw: BoomClient("network unreachable"))

    worker.enqueue_pull("qwen3:0.6b")
    q = broker.subscribe(GLOBAL_CHANNEL)
    try:
        worker._process_pull("qwen3:0.6b")
        entry = worker.pull_status("qwen3:0.6b")
        assert entry["status"] == "error"
        assert "network unreachable" in entry["error"]

        seen = []
        while True:
            try:
                seen.append(q.get_nowait())
            except queue_mod.Empty:
                break
        error_events = [p for k, p in seen if k == "job_progress"
                        and p.get("status") == "error"]
        assert error_events
        assert "network unreachable" in error_events[0]["error"]
    finally:
        broker.unsubscribe(GLOBAL_CHANNEL, q)


def test_process_pull_ignores_a_job_no_longer_queued(fresh_db, monkeypatch):
    """Mirrors _process()/_process_summary()'s own guard: a pull entry
    that isn't 'queued' anymore (already running, or gone) is a no-op,
    never restarted."""
    called = {"pull": False}

    class TrackingClient:
        _client = _FakeHTTPX()

        def pull(self, model, stream=True):
            called["pull"] = True
            return iter([])

    monkeypatch.setattr(worker.ollama, "Client", lambda **kw: TrackingClient())
    worker._process_pull("never-enqueued")
    assert called["pull"] is False


def test_request_cancel_pull_before_start_marks_cancelled(fresh_db, monkeypatch):
    """finding 1: Stop on a still-*queued* pull must not be silently
    dropped by _run()'s unconditional _clear_cancel() at dequeue-time —
    driven through the real _run() loop (not a direct _process_pull()
    call, which would bypass the dequeue step entirely and pass even
    with the bug present)."""
    called = {"pull": False}

    class TrackingClient:
        _client = _FakeHTTPX()

        def pull(self, model, stream=True):
            called["pull"] = True
            return iter([FakeChunk("downloading", completed=1, total=10)])

    monkeypatch.setattr(worker.ollama, "Client", lambda **kw: TrackingClient())
    monkeypatch.setattr(worker.ocr_service, "wait_for_abandoned", lambda: None)
    monkeypatch.setattr(worker, "_POLL_SECONDS", 0.01)

    worker.enqueue_pull("qwen3:0.6b")
    worker.request_cancel_pull("qwen3:0.6b")  # still 'queued' at this point

    worker._run(max_iterations=1)

    entry = worker.pull_status("qwen3:0.6b")
    assert entry["status"] == "cancelled"
    assert called["pull"] is False  # the download itself never started


def test_pull_driven_through_run_end_to_end_queued_running_done(
        fresh_db, monkeypatch):
    """finding 17: a pull driven through the real worker._run() loop
    (not a direct _process_pull() call) sees the full queued -> running
    -> done lifecycle, with job_started/job_progress/job_finished all
    firing on the global channel the way jobs.js/settings.js expect."""
    chunks = [
        FakeChunk("downloading", completed=50, total=100),
        FakeChunk("downloading", completed=100, total=100),
    ]
    fake_client = FakeClient(chunks)
    monkeypatch.setattr(worker.ollama, "Client", lambda **kw: fake_client)
    monkeypatch.setattr(worker.ocr_service, "wait_for_abandoned", lambda: None)
    monkeypatch.setattr(worker, "_POLL_SECONDS", 0.01)

    q = broker.subscribe(GLOBAL_CHANNEL)
    try:
        worker.enqueue_pull("qwen3:0.6b")
        assert worker.pull_status("qwen3:0.6b")["status"] == "queued"

        worker._run(max_iterations=1)

        entry = worker.pull_status("qwen3:0.6b")
        assert entry["status"] == "done"

        seen = []
        while True:
            try:
                seen.append(q.get_nowait())
            except queue_mod.Empty:
                break
        kinds = [k for k, _ in seen]
        assert "job_queued" in kinds
        assert "job_started" in kinds
        assert "job_progress" in kinds
        assert "job_finished" in kinds
        started = next(p for k, p in seen if k == "job_started")
        assert started == {"kind": "pull", "id": "qwen3:0.6b"}
        finished = next(p for k, p in seen if k == "job_finished")
        assert finished == {"kind": "pull", "id": "qwen3:0.6b"}
    finally:
        broker.unsubscribe(GLOBAL_CHANNEL, q)


def test_process_pull_uses_the_pull_specific_idle_timeout(fresh_db, monkeypatch):
    """finding 2: the client for a pull must be built with
    config.MODEL_PULL_IDLE_TIMEOUT, not the much shorter
    MODEL_LIST_TIMEOUT — the manifest/sha256-verify phases of a
    multi-GB pull can go well past 10s without a chunk."""
    seen_timeouts = []

    class TimeoutTrackingClient(FakeClient):
        pass

    def fake_ctor(**kw):
        seen_timeouts.append(kw.get("timeout"))
        return FakeClient([FakeChunk("success")])

    monkeypatch.setattr(worker.ollama, "Client", fake_ctor)

    worker.enqueue_pull("qwen3:0.6b")
    worker._process_pull("qwen3:0.6b")

    assert seen_timeouts == [config.MODEL_PULL_IDLE_TIMEOUT]
    assert config.MODEL_PULL_IDLE_TIMEOUT > config.MODEL_LIST_TIMEOUT


def test_list_pulls_always_includes_queued_and_running(fresh_db):
    worker.enqueue_pull("qwen3:0.6b")
    ids = [p["id"] for p in worker.list_pulls()]
    assert "qwen3:0.6b" in ids


def test_list_pulls_drops_terminal_entries_older_than_the_history_window(
        fresh_db, monkeypatch):
    """finding 5: a terminal (done/error/cancelled) pull must not stay
    in list_pulls()'s output forever — it ages out after
    _PULL_HISTORY_SECONDS so the Jobs page doesn't accumulate zombie
    rows for the life of the process."""
    worker.enqueue_pull("qwen3:0.6b")
    worker._pulls["qwen3:0.6b"]["status"] = "done"
    # Just finished: still shown.
    worker._pulls["qwen3:0.6b"]["finished_at"] = worker.time.monotonic()
    assert "qwen3:0.6b" in [p["id"] for p in worker.list_pulls()]

    # Finished long enough ago: aged out.
    worker._pulls["qwen3:0.6b"]["finished_at"] = (
        worker.time.monotonic() - worker._PULL_HISTORY_SECONDS - 1)
    assert "qwen3:0.6b" not in [p["id"] for p in worker.list_pulls()]


def test_list_pulls_never_drops_a_still_running_entry_regardless_of_age(
        fresh_db):
    worker.enqueue_pull("qwen3:0.6b")
    worker._pulls["qwen3:0.6b"]["status"] = "running"
    assert worker._pulls["qwen3:0.6b"]["finished_at"] is None
    assert "qwen3:0.6b" in [p["id"] for p in worker.list_pulls()]


def test_request_cancel_pull_on_queued_entry_sets_finished_at(fresh_db):
    """A queued-then-cancelled pull must age out of list_pulls() like any
    other terminal entry — this only works if request_cancel_pull's
    queued branch stamps finished_at too, not just the status."""
    worker.enqueue_pull("qwen3:0.6b")
    worker.request_cancel_pull("qwen3:0.6b")

    entry = worker.pull_status("qwen3:0.6b")
    assert entry["status"] == "cancelled"
    assert entry["finished_at"] is not None

    worker._pulls["qwen3:0.6b"]["finished_at"] = (
        worker.time.monotonic() - worker._PULL_HISTORY_SECONDS - 1)
    assert "qwen3:0.6b" not in [p["id"] for p in worker.list_pulls()]
