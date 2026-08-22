"""Phase 3 — Jobs: db.list_jobs()/queue_ahead() merging both job kinds,
the worker's pause gate (loop unit-tested with stub jobs, no real
thread), and the /api/jobs + pause/resume + delete-run routes."""

from __future__ import annotations

import queue as queue_mod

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
    """worker._queue/_paused and the broker's GLOBAL_CHANNEL subscriber
    list are process-global — never leak a stub job, a paused flag, or a
    forgotten subscription from one test (or file) into the next."""
    def drain():
        while True:
            try:
                worker._queue.get_nowait()
            except queue_mod.Empty:
                break
    drain()
    worker._paused.clear()
    broker._subscribers.pop(GLOBAL_CHANNEL, None)
    yield
    drain()
    worker._paused.clear()
    broker._subscribers.pop(GLOBAL_CHANNEL, None)


@pytest.fixture
def storage_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "STORAGE_DIR", tmp_path)
    return tmp_path


# --------------------------------------------------------------- db layer


def test_list_jobs_merges_ocr_and_summary_in_fifo_order(fresh_db):
    doc_id = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    run_id = db.create_ocr_run_and_activate(
        doc_id, "tesseract", "tesseract", 150, "nor+eng")
    summary_id = db.create_summary(doc_id, "qwen3:1.7b", "profile", None)

    conn = db.get_conn()
    with conn:
        conn.execute("UPDATE ocr_runs SET created_at = ? WHERE id = ?",
                     ("2026-01-01 10:00:00", run_id))
        conn.execute("UPDATE summaries SET created_at = ? WHERE id = ?",
                     ("2026-01-01 10:00:01", summary_id))

    jobs = db.list_jobs()
    assert [(j["kind"], j["id"]) for j in jobs] == \
        [("summary", summary_id), ("ocr", run_id)]

    ocr_job = next(j for j in jobs if j["kind"] == "ocr")
    summary_job = next(j for j in jobs if j["kind"] == "summary")
    assert ocr_job["queue_position"] == 0  # created first -> processed first
    assert summary_job["queue_position"] == 1
    assert ocr_job["doc_name"] == "a.pdf"
    assert ocr_job["doc_id"] == doc_id


def test_list_jobs_carries_output_language_for_summary_not_ocr(fresh_db):
    """F1: the union SQL must select summaries.output_language (NULL for
    the ocr arm) so a Translate-preset re-run built from a job dict never
    silently drops the language."""
    doc_id = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    run_id = db.create_ocr_run_and_activate(
        doc_id, "tesseract", "tesseract", 150, "nor+eng")
    summary_id = db.create_summary(
        doc_id, "qwen3:1.7b", "translate", None,
        output_language="Norwegian")

    jobs = {j["kind"]: j for j in db.list_jobs()}
    assert jobs["summary"]["id"] == summary_id
    assert jobs["summary"]["output_language"] == "Norwegian"
    assert jobs["ocr"]["id"] == run_id
    assert jobs["ocr"]["output_language"] is None


def test_list_jobs_position_none_once_dequeued(fresh_db):
    doc_id = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    run_id = db.create_ocr_run_and_activate(
        doc_id, "tesseract", "tesseract", 150, "nor+eng")
    db.finish_ocr_run(run_id, total_ms=500)

    job = next(j for j in db.list_jobs() if j["kind"] == "ocr")
    assert job["status"] == "done"
    assert job["queue_position"] is None
    assert job["total_ms"] == 500


def test_queue_ahead_counts_both_kinds_in_fifo_order(fresh_db):
    doc_a = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    run_a = db.create_ocr_run_and_activate(
        doc_a, "tesseract", "tesseract", 150, "nor+eng")

    doc_s = db.create_document("s.pdf", ".pdf", "tesseract", 150)
    summary_id = db.create_summary(doc_s, "qwen3:1.7b", "profile", None)

    doc_b = db.create_document("b.pdf", ".pdf", "tesseract", 150)
    run_b = db.create_ocr_run_and_activate(
        doc_b, "tesseract", "tesseract", 150, "nor+eng")

    conn = db.get_conn()
    with conn:
        conn.execute("UPDATE ocr_runs SET created_at = ? WHERE id = ?",
                     ("2026-01-01 10:00:00", run_a))
        conn.execute("UPDATE summaries SET created_at = ? WHERE id = ?",
                     ("2026-01-01 10:00:01", summary_id))
        conn.execute("UPDATE ocr_runs SET created_at = ? WHERE id = ?",
                     ("2026-01-01 10:00:02", run_b))

    # run_a and the summary are both ahead of run_b's queued job.
    assert db.queue_ahead(doc_b) == 2
    assert db.queue_ahead(doc_a) == 0


# ------------------------------------------------------------ worker loop


def test_run_loop_paused_does_not_dequeue(fresh_db, monkeypatch):
    processed = []
    monkeypatch.setattr(worker, "_process",
                        lambda run_id: processed.append(("ocr", run_id)))
    monkeypatch.setattr(worker, "_process_summary",
                        lambda sid: processed.append(("summary", sid)))
    monkeypatch.setattr(worker.ocr_service, "wait_for_abandoned", lambda: None)
    monkeypatch.setattr(worker, "_POLL_SECONDS", 0.01)

    worker._paused.set()
    worker.enqueue_run(1)

    worker._run(max_iterations=5)

    assert processed == []
    assert worker._queue.qsize() == 1


def test_run_loop_resume_drains_queue(fresh_db, monkeypatch):
    processed = []
    monkeypatch.setattr(worker, "_process",
                        lambda run_id: processed.append(("ocr", run_id)))
    monkeypatch.setattr(worker, "_process_summary",
                        lambda sid: processed.append(("summary", sid)))
    monkeypatch.setattr(worker.ocr_service, "wait_for_abandoned", lambda: None)
    monkeypatch.setattr(worker, "_POLL_SECONDS", 0.01)

    worker.enqueue_run(1)
    worker.enqueue_summary(2)

    worker._run(max_iterations=2)

    assert processed == [("ocr", 1), ("summary", 2)]
    assert worker._queue.empty()


def test_process_summary_publishes_throttled_progress_on_global_channel(
        fresh_db, storage_dir, monkeypatch):
    """F13: _process_summary published nothing on the global channel, so
    a running summary's Jobs-page row looked dead — throttled roughly
    1/s off cumulative streamed chars, mirroring OCR's own page-progress
    emit rate."""
    doc_id = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    run_id = db.create_ocr_run_and_activate(
        doc_id, "tesseract", "tesseract", 150, "nor+eng")
    db.set_document_page_count(doc_id, 1)
    db.init_run_pages(run_id, 1)
    db.set_run_page(run_id, 1, "done", "hello world")
    db.finish_ocr_run(run_id)
    db.set_document_status(doc_id, "done")
    summary_id = db.create_summary(doc_id, "qwen3:1.7b", "profile", None)

    # Deterministic clock so the 1s throttle window is exercised exactly:
    # first chunk always emits (nothing published yet), the second is
    # too soon (+0.5s), the third clears the window (+0.6s more = 1.1s).
    clock = [0.0]
    monkeypatch.setattr(worker.time, "monotonic", lambda: clock[0])

    def fake_summarize(model, messages, emit, cancelled=None):
        emit("summary_chunk", {"text": "a" * 10})
        clock[0] += 0.5
        emit("summary_chunk", {"text": "b" * 10})
        clock[0] += 0.6
        emit("summary_chunk", {"text": "c" * 10})
        return "final text", "", {}

    monkeypatch.setattr(worker.summarizer, "summarize", fake_summarize)

    q = broker.subscribe(GLOBAL_CHANNEL)
    try:
        worker._process_summary(summary_id)
        seen = []
        while True:
            try:
                seen.append(q.get_nowait())
            except queue_mod.Empty:
                break
    finally:
        broker.unsubscribe(GLOBAL_CHANNEL, q)

    progress = [p for k, p in seen if k == "job_progress" and p["kind"] == "summary"]
    assert len(progress) == 2
    assert progress[0] == {"kind": "summary", "id": summary_id,
                           "doc_id": doc_id, "phase": "summarizing",
                           "chars": 10}
    assert progress[1]["chars"] == 30


def test_pause_queue_sets_flag_and_persists_setting(fresh_db):
    assert db.effective_queue_paused() is False
    worker.pause_queue()
    assert worker.is_queue_paused() is True
    assert db.effective_queue_paused() is True

    worker.resume_queue()
    assert worker.is_queue_paused() is False
    assert db.effective_queue_paused() is False


def test_restore_paused_state_survives_restart(fresh_db):
    """A restart must not silently un-pause the box: start_worker() calls
    this to re-derive the in-memory Event from the persisted setting,
    without spinning up a real worker thread (never done in this suite —
    see test_routes_runs.py's fixture docstring)."""
    db.set_setting("queue_paused", "true")
    assert worker.is_queue_paused() is False  # Event itself is fresh per process

    worker._restore_paused_state()
    assert worker.is_queue_paused() is True

    db.set_setting("queue_paused", "false")
    worker._restore_paused_state()
    assert worker.is_queue_paused() is False


# --------------------------------------------------------------- routes


@pytest.fixture
def client(fresh_db, monkeypatch):
    enqueued_runs = []
    enqueued_summaries = []
    monkeypatch.setattr(worker, "enqueue_run", lambda run_id: enqueued_runs.append(run_id))
    monkeypatch.setattr(worker, "enqueue_summary",
                        lambda sid: enqueued_summaries.append(sid))
    # This blueprint-only Flask() (never app.create_app()) defaults its
    # template/static folders relative to *this test file*, not app.py —
    # /jobs renders jobs.html, so point them at the real app directory.
    flask_app = Flask(
        __name__,
        template_folder=str(config.BASE_DIR / "templates"),
        static_folder=str(config.BASE_DIR / "static"),
    )
    flask_app.register_blueprint(routes.bp)
    flask_app.testing = True
    with flask_app.test_client() as test_client:
        yield test_client, enqueued_runs, enqueued_summaries


def test_api_jobs_returns_snapshot_with_queue_paused(client):
    test_client, _, _ = client
    doc_id = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    db.create_ocr_run_and_activate(doc_id, "tesseract", "tesseract", 150, "nor+eng")

    resp = test_client.get("/api/jobs")
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["queue_paused"] is False
    assert any(j["doc_id"] == doc_id for j in body["jobs"])


def test_jobs_page_returns_200(client):
    test_client, _, _ = client
    resp = test_client.get("/jobs")
    assert resp.status_code == 200


def test_pause_and_resume_routes_toggle_state(client):
    test_client, _, _ = client
    resp = test_client.post("/api/queue/pause")
    assert resp.status_code == 200
    assert resp.get_json()["queue_paused"] is True
    assert db.effective_queue_paused() is True

    resp = test_client.post("/api/queue/resume")
    assert resp.status_code == 200
    assert resp.get_json()["queue_paused"] is False
    assert db.effective_queue_paused() is False


def test_delete_run_refuses_while_active_then_succeeds_when_terminal(client):
    test_client, _, _ = client
    doc_id = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    run_id = db.create_ocr_run_and_activate(
        doc_id, "tesseract", "tesseract", 150, "nor+eng")

    resp = test_client.post(
        f"/doc/{doc_id}/run/{run_id}/delete",
        headers={"Accept": "application/json"},
    )
    assert resp.status_code == 409

    db.finish_ocr_run(run_id, total_ms=10)
    resp = test_client.post(
        f"/doc/{doc_id}/run/{run_id}/delete",
        headers={"Accept": "application/json"},
    )
    assert resp.status_code == 200
    assert db.get_ocr_run(run_id) is None


def test_stop_queued_job_marks_cancelled_without_worker_involvement(client):
    """The Jobs 'Stop' action on a still-queued OCR job reuses the
    existing /doc/<id>/stop route — no _cancelled/_active_clients
    bookkeeping is ever touched for a job the worker never picked up."""
    test_client, _, _ = client
    doc_id = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    run_id = db.create_ocr_run_and_activate(
        doc_id, "tesseract", "tesseract", 150, "nor+eng")

    resp = test_client.post(f"/doc/{doc_id}/stop")
    assert resp.status_code in (200, 303)

    run = db.get_ocr_run(run_id)
    assert run["status"] == "cancelled"
    job = next(j for j in db.list_jobs() if j["kind"] == "ocr" and j["id"] == run_id)
    assert job["status"] == "cancelled"
    assert job["queue_position"] is None


# ---------------------------------------------------- review round: db layer


def test_list_jobs_queue_position_correct_when_queued_count_exceeds_limit(fresh_db):
    """finding 3: queue_position must come from an unbounded query, never
    from the LIMIT-ed display rows — otherwise a queued job pushed past
    the cutoff silently corrupts the position of the ones still shown."""
    doc_id = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    run_a = db.create_ocr_run_and_activate(
        doc_id, "tesseract", "tesseract", 150, "nor+eng")
    run_b = db.create_ocr_run(doc_id, "tesseract", "tesseract", 150, "nor+eng")
    run_c = db.create_ocr_run(doc_id, "tesseract", "tesseract", 150, "nor+eng")

    conn = db.get_conn()
    with conn:
        conn.execute("UPDATE ocr_runs SET created_at = ? WHERE id = ?",
                     ("2026-01-01 10:00:00", run_a))
        conn.execute("UPDATE ocr_runs SET created_at = ? WHERE id = ?",
                     ("2026-01-01 10:00:01", run_b))
        conn.execute("UPDATE ocr_runs SET created_at = ? WHERE id = ?",
                     ("2026-01-01 10:00:02", run_c))

    jobs = {j["id"]: j for j in db.list_jobs(limit=2)}
    assert run_a not in jobs  # oldest — truncated out by the display limit
    assert jobs[run_b]["queue_position"] == 1
    assert jobs[run_c]["queue_position"] == 2


def test_queue_ahead_counts_in_flight_run_and_summary(fresh_db):
    """finding 2: an in-flight OCR run ('rendering'/'ocr') or a running
    summary must count as ahead too — queue_ahead used to only look at
    status='queued', hiding the job actually holding up the queue (e.g.
    a multi-minute GLM page mid-flight)."""
    doc_running = db.create_document("running.pdf", ".pdf", "qwen3:1.7b", 150)
    run_running = db.create_ocr_run_and_activate(
        doc_running, "ollama", "qwen3:1.7b", 150, None)
    db.set_run_status(run_running, "ocr")

    doc_b = db.create_document("b.pdf", ".pdf", "tesseract", 150)
    run_b = db.create_ocr_run_and_activate(
        doc_b, "tesseract", "tesseract", 150, "nor+eng")

    assert db.queue_ahead(doc_b) == 1

    summary_doc = db.create_document("s.pdf", ".pdf", "tesseract", 150)
    summary_id = db.create_summary(summary_doc, "qwen3:1.7b", "profile", None)
    db.set_summary_running(summary_id, "1", 10)

    assert db.queue_ahead(doc_b) == 2


def test_queue_ahead_and_list_jobs_agree_on_same_second_ordering(fresh_db):
    """finding 4: both functions sort by the identical (created_at, kind,
    id) tuple, so a same-second multi-upload never disagrees about how
    many jobs are ahead of a given one."""
    doc_a = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    run_a = db.create_ocr_run_and_activate(
        doc_a, "tesseract", "tesseract", 150, "nor+eng")

    doc_s = db.create_document("s.pdf", ".pdf", "tesseract", 150)
    summary_id = db.create_summary(doc_s, "qwen3:1.7b", "profile", None)

    doc_b = db.create_document("b.pdf", ".pdf", "tesseract", 150)
    run_b = db.create_ocr_run_and_activate(
        doc_b, "tesseract", "tesseract", 150, "nor+eng")

    same_second = "2026-01-01 10:00:00"
    conn = db.get_conn()
    with conn:
        conn.execute("UPDATE ocr_runs SET created_at = ? WHERE id = ?",
                     (same_second, run_a))
        conn.execute("UPDATE summaries SET created_at = ? WHERE id = ?",
                     (same_second, summary_id))
        conn.execute("UPDATE ocr_runs SET created_at = ? WHERE id = ?",
                     (same_second, run_b))

    ahead = db.queue_ahead(doc_b)
    jobs = {(j["kind"], j["id"]): j for j in db.list_jobs()}
    assert jobs[("ocr", run_a)]["queue_position"] == 0
    assert jobs[("ocr", run_b)]["queue_position"] == 1
    assert jobs[("summary", summary_id)]["queue_position"] == 2
    # The core consistency claim: "how many are ahead of run_b" from
    # queue_ahead() must equal run_b's own 0-based position from list_jobs().
    assert ahead == jobs[("ocr", run_b)]["queue_position"] == 1


def test_delete_ocr_run_reconciliation_promotes_done_sibling(
        fresh_db, storage_dir):
    """finding 8, promote arm: deleting the active (failed) run falls
    back to the newest 'done' run, mirrored onto the document row, with
    result.md rewritten from that run's pages."""
    doc_id = db.create_document("a.pdf", ".pdf", "tesseract", 150)

    run1 = db.create_ocr_run(doc_id, "tesseract", "tesseract", 150, "nor+eng")
    db.init_run_pages(run1, 2)
    db.set_run_page(run1, 1, "done", "hello")
    db.set_run_page(run1, 2, "done", "world")
    db.finish_ocr_run(run1, total_ms=100)

    run2 = db.create_ocr_run_and_activate(
        doc_id, "ollama", "qwen3:1.7b", 150, None)
    db.fail_ocr_run(run2, "boom")
    db.set_document_status(doc_id, "error", "boom")

    base = worker.doc_dir(doc_id)
    base.mkdir(parents=True, exist_ok=True)
    (base / "result.md").write_text("stale content from run2", encoding="utf-8")

    result = db.delete_ocr_run(run2)
    assert result == {"reconciled": True, "doc_id": doc_id,
                       "promoted_run_id": run1}

    doc = db.get_document(doc_id)
    assert doc["active_run_id"] == run1
    assert doc["status"] == "done"
    assert doc["error"] is None
    assert doc["model"] == "tesseract"
    assert doc["dpi"] == 150

    worker.reconcile_deleted_run(result["doc_id"], result["promoted_run_id"])
    assert (base / "result.md").read_text(encoding="utf-8") == "hello\n\nworld"


def test_delete_ocr_run_reconciliation_when_none_remain(fresh_db, storage_dir):
    """finding 8, none-remain arm: deleting the only run leaves the
    document honestly 'error' with no stale result.md on disk."""
    doc_id = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    run1 = db.create_ocr_run_and_activate(
        doc_id, "tesseract", "tesseract", 150, "nor+eng")
    db.fail_ocr_run(run1, "boom")
    db.set_document_status(doc_id, "error", "boom")

    base = worker.doc_dir(doc_id)
    base.mkdir(parents=True, exist_ok=True)
    (base / "result.md").write_text("stale", encoding="utf-8")

    result = db.delete_ocr_run(run1)
    assert result == {"reconciled": True, "doc_id": doc_id,
                       "promoted_run_id": None}

    doc = db.get_document(doc_id)
    assert doc["active_run_id"] is None
    assert doc["status"] == "error"
    assert doc["error"] == "No OCR runs remain — start a new run."

    worker.reconcile_deleted_run(result["doc_id"], result["promoted_run_id"])
    assert not (base / "result.md").exists()


# ------------------------------------------------------ review round: worker


def test_enqueue_publishes_job_queued_on_global_channel(fresh_db):
    doc_id = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    run_id = db.create_ocr_run_and_activate(
        doc_id, "tesseract", "tesseract", 150, "nor+eng")

    q = broker.subscribe(GLOBAL_CHANNEL)
    try:
        worker.enqueue_run(run_id)
        kind, payload = q.get(timeout=1)
        assert kind == "job_queued"
        assert payload["kind"] == "ocr"
        assert payload["id"] == run_id
        assert payload["doc_id"] == doc_id
        assert payload["doc_name"] == "a.pdf"
    finally:
        broker.unsubscribe(GLOBAL_CHANNEL, q)


def test_enqueue_summary_publishes_job_queued(fresh_db):
    doc_id = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    summary_id = db.create_summary(doc_id, "qwen3:1.7b", "profile", None)

    q = broker.subscribe(GLOBAL_CHANNEL)
    try:
        worker.enqueue_summary(summary_id)
        kind, payload = q.get(timeout=1)
        assert kind == "job_queued"
        assert payload == {"kind": "summary", "id": summary_id,
                           "doc_id": doc_id, "doc_name": "a.pdf",
                           "model": "qwen3:1.7b"}
    finally:
        broker.unsubscribe(GLOBAL_CHANNEL, q)


def test_run_loop_publishes_job_started_and_finished_on_global_channel(
        fresh_db, monkeypatch):
    monkeypatch.setattr(worker, "_process", lambda run_id: None)
    monkeypatch.setattr(worker, "_process_summary", lambda sid: None)
    monkeypatch.setattr(worker.ocr_service, "wait_for_abandoned", lambda: None)
    monkeypatch.setattr(worker, "_POLL_SECONDS", 0.01)

    q = broker.subscribe(GLOBAL_CHANNEL)
    try:
        worker._queue.put(("ocr", 42))
        worker._run(max_iterations=1)
        seen = []
        while True:
            try:
                seen.append(q.get_nowait())
            except queue_mod.Empty:
                break
        assert [kind for kind, _ in seen] == ["job_started", "job_finished"]
        assert seen[0][1] == {"kind": "ocr", "id": 42}
        assert seen[1][1] == {"kind": "ocr", "id": 42}
    finally:
        broker.unsubscribe(GLOBAL_CHANNEL, q)


def test_process_publishes_job_progress_on_global_channel(
        fresh_db, storage_dir, monkeypatch):
    doc_id = db.create_document("a.pdf", ".pdf", "qwen3:1.7b", 150)
    run_id = db.create_ocr_run_and_activate(
        doc_id, "ollama", "qwen3:1.7b", 150, None)

    def fake_render_pdf(pdf_path, dpi, pages_dir, thumbs_dir, emit,
                        cancelled=None):
        emit("page_count", {"total": 1})
        return [pages_dir / "page_0001.png"]

    def fake_recognize_images(model, image_paths, emit, page_done,
                              cancelled=None, register_client=None,
                              langs=None):
        emit("progress", {"phase": "ocr", "current": 1, "total": 1})
        page_done(1, "done", "hello", {}, 10)
        return ["hello"]

    monkeypatch.setattr(ocr_service, "cached_render", lambda *a, **k: None)
    monkeypatch.setattr(ocr_service, "render_pdf", fake_render_pdf)
    monkeypatch.setattr(ocr_service, "recognize_images", fake_recognize_images)

    q = broker.subscribe(GLOBAL_CHANNEL)
    try:
        worker._process(run_id)
        progress_events = []
        while True:
            try:
                kind, payload = q.get_nowait()
            except queue_mod.Empty:
                break
            if kind == "job_progress":
                progress_events.append(payload)
        assert progress_events == [{
            "kind": "ocr", "id": run_id, "doc_id": doc_id,
            "phase": "ocr", "current": 1, "total": 1,
        }]
    finally:
        broker.unsubscribe(GLOBAL_CHANNEL, q)


def test_pause_mid_first_job_then_resume_drains_remaining(fresh_db, monkeypatch):
    """The plan's "Done when" scenario, driven with stub jobs: pause
    fires *during* the first job (as if another request paused the queue
    while it ran) — the first job still finishes, the queue then holds,
    and resuming drains the rest."""
    processed = []

    def fake_process(run_id):
        if run_id == 1:
            worker.pause_queue()
        processed.append(("ocr", run_id))

    monkeypatch.setattr(worker, "_process", fake_process)
    monkeypatch.setattr(worker, "_process_summary",
                        lambda sid: processed.append(("summary", sid)))
    monkeypatch.setattr(worker.ocr_service, "wait_for_abandoned", lambda: None)
    monkeypatch.setattr(worker, "_POLL_SECONDS", 0.01)

    worker.enqueue_run(1)
    worker.enqueue_summary(2)
    worker.enqueue_run(3)

    worker._run(max_iterations=5)
    assert processed == [("ocr", 1)]
    assert worker.is_queue_paused() is True
    assert worker._queue.qsize() == 2

    worker.resume_queue()
    worker._run(max_iterations=2)
    assert processed == [("ocr", 1), ("summary", 2), ("ocr", 3)]
    assert worker._queue.empty()


def test_pause_race_after_get_requeues_without_starting_job(fresh_db, monkeypatch):
    """finding 5: pause_queue() flipping the flag *after* _queue.get()
    already returned an item must still prevent that job from starting —
    the item goes back on the queue instead."""
    processed = []
    monkeypatch.setattr(worker, "_process",
                        lambda run_id: processed.append(run_id))
    monkeypatch.setattr(worker.ocr_service, "wait_for_abandoned", lambda: None)
    monkeypatch.setattr(worker, "_POLL_SECONDS", 0.01)

    worker.enqueue_run(7)
    worker._paused.set()  # simulate the race: flag flips right after get()

    worker._run(max_iterations=1)

    assert processed == []
    assert worker._queue.qsize() == 1
    assert worker._queue.get_nowait() == ("ocr", 7)


# ------------------------------------------------------ review round: routes


def test_jobs_events_snapshot_content_and_unsubscribe_on_close(fresh_db):
    doc_id = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    db.create_ocr_run_and_activate(doc_id, "tesseract", "tesseract", 150, "nor+eng")

    resp = routes.jobs_events()
    gen = resp.response
    chunk = next(iter(gen))
    if isinstance(chunk, bytes):
        chunk = chunk.decode("utf-8")
    assert chunk.startswith("event: snapshot\n")
    assert '"jobs"' in chunk
    assert '"queue_paused"' in chunk
    assert str(doc_id) in chunk

    assert len(broker._subscribers.get(GLOBAL_CHANNEL, [])) == 1
    gen.close()
    assert not broker._subscribers.get(GLOBAL_CHANNEL)


def test_delete_run_404_on_doc_run_mismatch(client):
    test_client, _, _ = client
    doc_a = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    run_a = db.create_ocr_run_and_activate(
        doc_a, "tesseract", "tesseract", 150, "nor+eng")
    db.finish_ocr_run(run_a, total_ms=5)
    doc_b = db.create_document("b.pdf", ".pdf", "tesseract", 150)

    resp = test_client.post(
        f"/doc/{doc_b}/run/{run_a}/delete",
        headers={"Accept": "application/json"},
    )
    assert resp.status_code == 404
