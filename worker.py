"""Single background OCR worker: FIFO queue of run/summary ids.

One job processes at a time — the OCR model saturates all four Pi cores,
so concurrency would only slow every job down. State transitions and page
texts are persisted to SQLite as they happen; live events fan out through
the EventBroker for SSE clients.
"""

from __future__ import annotations

import queue
import threading
import time
from datetime import datetime

import ollama

import config
import db
import ocr_service
import summarizer
from events import GLOBAL_CHANNEL, broker

# Jobs are (kind, id): ("ocr", run_id) for an OCR run, ("summary",
# summary_id), or ("pull", model) for a Settings-page model pull (Phase
# 5). One queue for all three — Ollama runs one model at a time on this
# box, and a pull competes for the same RAM budget as OCR/summaries.
_queue: queue.Queue[tuple[str, int | str]] = queue.Queue()
_started = threading.Event()
_cancel_lock = threading.Lock()
_cancelled: set[tuple[str, int | str]] = set()
_active_clients: dict[tuple[str, int | str], object] = {}

# Flipped by pause_queue()/resume_queue() (both run in-process — gunicorn
# is workers=1 — so an in-memory Event is enough for same-process
# routes); start_worker() re-derives it from the persisted setting so a
# restart does not silently un-pause the box.
_paused = threading.Event()
# How often _run() re-checks the pause flag / polls an empty queue.
# Deliberately short: a real pause must take effect quickly, and a job
# already popped off the queue is never interrupted by it either way.
_POLL_SECONDS = 1.0


def is_queue_paused() -> bool:
    return _paused.is_set()


def pause_queue() -> None:
    """Pause the queue between jobs; whatever is running now keeps running."""
    db.set_setting("queue_paused", "true")
    _paused.set()
    broker.publish(GLOBAL_CHANNEL, "queue_paused", {})
    for doc_id in db.list_active_document_ids():
        broker.publish(doc_id, "queue_state", {"paused": True})


def resume_queue() -> None:
    db.set_setting("queue_paused", "false")
    _paused.clear()
    broker.publish(GLOBAL_CHANNEL, "queue_resumed", {})
    for doc_id in db.list_active_document_ids():
        broker.publish(doc_id, "queue_state", {"paused": False})


def _publish_job_queued(kind: str, job_id: int) -> None:
    """Broadcast a job's arrival on the global channel — the only signal
    an open Jobs page gets while the queue is paused, when job_started/
    job_finished never fire (finding 1a). Covers every enqueue path in
    one place: upload(), new_run(), summarize() and a Jobs-page re-run
    all call enqueue_run()/enqueue_summary(); so does the stale-run
    requeue at boot."""
    row = db.get_ocr_run(job_id) if kind == "ocr" else db.get_summary(job_id)
    if row is None:
        return
    doc = db.get_document(row["doc_id"])
    broker.publish(GLOBAL_CHANNEL, "job_queued", {
        "kind": kind, "id": job_id, "doc_id": row["doc_id"],
        "doc_name": doc["original_name"] if doc is not None else None,
        "model": row["model"],
    })


def enqueue_run(run_id: int) -> None:
    _queue.put(("ocr", run_id))
    _publish_job_queued("ocr", run_id)


def enqueue_summary(summary_id: int) -> None:
    _queue.put(("summary", summary_id))
    _publish_job_queued("summary", summary_id)


# ------------------------------------------------------------- model pulls

# Pulls are not ``ocr_runs``/``summaries`` rows — there is nothing to
# persist a pull's progress into, and a half-finished pull on restart is
# simply abandoned (the user re-pulls). This in-process dict is therefore
# the only record of a pull; safe only because gunicorn stays workers=1.
# Keyed by model name — one entry per model ever pulled this process,
# most recent attempt wins.
_pull_lock = threading.Lock()
_pulls: dict[str, dict] = {}


# A finished pull (done/error/cancelled) stays visible to list_pulls()
# for this long after it ended, so a Jobs/Settings page gets one last
# look at the terminal state; older than that it is dropped rather than
# accumulating for the life of the process (finding 5) — there is no
# DB row backing a pull the way there is for ocr_runs/summaries, so
# nothing else ever bounds this dict's size.
_PULL_HISTORY_SECONDS = 30.0


def enqueue_pull(model: str) -> None:
    """Queue a model pull through the same worker queue as OCR/summary
    jobs — never concurrent with them, so a pull never stacks a second
    model's download/load on top of one already resident (finding: the
    RAM budget constraint applies just as much to a pull as to OCR).
    Raises ``ValueError`` if this model is already queued or pulling.
    """
    with _pull_lock:
        existing = _pulls.get(model)
        if existing is not None and existing["status"] in ("queued", "running"):
            raise ValueError(f"{model!r} is already being pulled.")
        _pulls[model] = {
            "kind": "pull", "id": model, "model": model, "status": "queued",
            "message": None, "completed": 0, "total": 0, "error": None,
            "finished_at": None,
        }
    _queue.put(("pull", model))
    broker.publish(GLOBAL_CHANNEL, "job_queued", {
        "kind": "pull", "id": model, "doc_id": None, "doc_name": model,
        "model": model,
    })


def pull_status(model: str) -> dict | None:
    with _pull_lock:
        entry = _pulls.get(model)
        return dict(entry) if entry is not None else None


def list_pulls() -> list[dict]:
    """Snapshot of every pull still worth showing, merged onto
    ``db.list_jobs()``'s rows by the Jobs and Settings pages (pulls have
    no DB row of their own). Queued/running entries are always included;
    a terminal one is dropped ``_PULL_HISTORY_SECONDS`` after it
    finished (finding 5).

    Ordering is plain dict insertion order — the order each distinct
    model was *first ever* enqueued this process. Re-pulling a model
    reuses its existing key, so that does not move it; this is not a
    "most recently started" ordering.
    """
    now = time.monotonic()
    with _pull_lock:
        return [
            dict(entry) for entry in _pulls.values()
            if entry["finished_at"] is None
            or now - entry["finished_at"] <= _PULL_HISTORY_SECONDS
        ]


def _request_cancel(job: tuple[str, int | str]) -> None:
    with _cancel_lock:
        _cancelled.add(job)
        client = _active_clients.get(job)
    if client is not None:
        # Force-close the HTTP connection: unblocks a request stuck in the
        # model's silent prefill (no tokens = no cancel checkpoints) and
        # makes Ollama abort the generation server-side.
        try:
            client._client.close()
        except Exception:
            pass


def request_cancel_run(run_id: int) -> None:
    """Ask the worker to abandon this run, interrupting Ollama if blocked."""
    _request_cancel(("ocr", run_id))


def request_cancel_summary(summary_id: int) -> None:
    _request_cancel(("summary", summary_id))


def request_cancel_pull(model: str) -> None:
    """Abandon a pull. A 'running' pull is cancelled the same way an
    OCR/summary Stop is — force-close the client's connection; Ollama
    notices and drops the download. Cheap to support because
    ``_request_cancel``/``_active_clients`` are already generic over any
    ``(kind, id)`` job, pull included.

    A still-'queued' pull is different (finding 1): ``_run()`` calls
    ``_clear_cancel()`` unconditionally the moment it dequeues a job, to
    guarantee a *freshly started* job never inherits a stale cancel flag
    from an earlier attempt at the same id. That guarantee is exactly
    what would silently wipe a Stop requested while this pull was still
    sitting in the queue — the flag would be gone by the time
    ``_process_pull`` ever looked at it, and the download would proceed
    in full. So a 'queued' entry is marked 'cancelled' directly in the
    registry instead of going through the ``_cancelled`` flag at all;
    ``_process_pull``'s own guard (only ever starts an entry that is
    still 'queued') then turns the eventually-dequeued job into a no-op,
    mirroring ``routes.stop_summary``'s queued branch.
    """
    with _pull_lock:
        entry = _pulls.get(model)
        status = entry["status"] if entry is not None else None
        if status == "queued":
            entry["status"] = "cancelled"
            entry["finished_at"] = time.monotonic()
    if status == "queued":
        broker.publish(GLOBAL_CHANNEL, "job_progress", {
            "kind": "pull", "id": model, "status": "cancelled",
            "completed": 0, "total": 0,
        })
        return
    if status == "running":
        _request_cancel(("pull", model))
    # else: nothing to cancel (missing entry, or already terminal) —
    # a no-op, so this never grows ``_cancelled`` for a job that was
    # never actually running (finding 8's route-level guard is the
    # primary defense; this is the belt-and-braces backstop).


def _register_client(job: tuple[str, int | str], client) -> None:
    with _cancel_lock:
        _active_clients[job] = client


def _is_cancelled(job: tuple[str, int | str]) -> bool:
    with _cancel_lock:
        return job in _cancelled


def _clear_cancel(job: tuple[str, int | str]) -> None:
    with _cancel_lock:
        _cancelled.discard(job)
        _active_clients.pop(job, None)


def _restore_paused_state() -> None:
    """Re-derive the in-memory pause flag from the persisted setting.

    Called once at boot: pause_queue()/resume_queue() flip ``_paused``
    directly (no restart needed to take effect within one process), but a
    restart must not silently un-pause the box — the Event itself does
    not survive a process restart, the setting row does.
    """
    if db.effective_queue_paused():
        _paused.set()
    else:
        _paused.clear()


def start_worker() -> None:
    """Start the worker thread exactly once per process."""
    if _started.is_set():
        return
    _started.set()
    db.init_db()
    _restore_paused_state()
    db.requeue_stale_summaries()
    for run_id in db.requeue_stale_runs():
        enqueue_run(run_id)
    thread = threading.Thread(target=_run, name="ocr-worker", daemon=True)
    thread.start()


def doc_dir(doc_id: int):
    return config.STORAGE_DIR / str(doc_id)


def reconcile_deleted_run(doc_id: int, promoted_run_id: int | None) -> None:
    """Filesystem half of ``db.delete_ocr_run()``'s reconciliation
    (finding 8) — call only when it reports ``reconciled: True``; a
    delete that did not touch the document's active run changes nothing
    here either.

    Rewrites ``result.md`` from the promoted run's pages, or removes it
    if no run remains active. A no-op if the document's directory is
    already gone (deleted out from under this call) — nothing to
    reconcile in that case.
    """
    base = doc_dir(doc_id)
    if not base.exists():
        return
    result_path = base / "result.md"
    if promoted_run_id is None:
        result_path.unlink(missing_ok=True)
        return
    texts = db.get_run_page_texts(promoted_run_id)
    ocr_service.save_markdown_atomic(result_path, "\n\n".join(texts))


def _log_writer(doc_id: int):
    """Append-only writer for a document's log.txt; returns (file, log_line)."""
    base = doc_dir(doc_id)
    base.mkdir(parents=True, exist_ok=True)
    log_file = open(base / "log.txt", "a", encoding="utf-8")

    def log_line(message: str) -> None:
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        log_file.write(f"[{stamp}] {message}\n")
        log_file.flush()

    return log_file, log_line


def _run(max_iterations: int | None = None) -> None:
    """The worker loop. ``max_iterations`` is only ever set by tests — one
    iteration is one pause-check-and-poll cycle, not one completed job, so
    tests can drive the loop deterministically without a real thread.
    """
    iterations = 0
    while max_iterations is None or iterations < max_iterations:
        iterations += 1
        if _paused.is_set():
            # Never pop from the queue while paused — a job already
            # running (popped before pause_queue() was called) is
            # unaffected and keeps going to completion regardless.
            time.sleep(_POLL_SECONDS)
            continue
        try:
            kind, job_id = _queue.get(timeout=_POLL_SECONDS)
        except queue.Empty:
            continue
        if _paused.is_set():
            # pause_queue() raced with this get(): the item was already
            # popped by the time the flag flipped. A job must never start
            # after /api/queue/pause has returned, so push it back rather
            # than process it now. This re-queues to the back of the
            # line — a technical reorder behind anything enqueued in the
            # meantime — which is acceptable on a single-worker box where
            # "behind" only ever means the next poll, not another job's
            # worth of time (finding 5).
            _queue.task_done()
            _queue.put((kind, job_id))
            continue
        # A cancel flag set while nothing was running would otherwise
        # survive here and abort this job the moment it starts; a freshly
        # dequeued job always begins uncancelled.
        _clear_cancel((kind, job_id))
        broker.publish(GLOBAL_CHANNEL, "job_started",
                       {"kind": kind, "id": job_id})
        try:
            # A Stop abandons its Ollama request rather than killing it;
            # let it drain before this job loads another model.
            ocr_service.wait_for_abandoned()
            if kind == "summary":
                _process_summary(job_id)
            elif kind == "pull":
                _process_pull(job_id)
            else:
                _process(job_id)
        except Exception as exc:  # last-resort guard: worker must survive
            if kind == "summary":
                db.fail_summary(job_id, f"Unexpected failure: {exc}")
                row = db.get_summary(job_id)
                if row is not None:
                    broker.publish(row["doc_id"], "summary_error",
                                   {"id": job_id, "message": str(exc)})
            elif kind == "pull":
                # _process_pull() catches everything it can itself; this
                # is only the unforeseen case, same "last-resort" role as
                # the ocr/summary branches above.
                with _pull_lock:
                    entry = _pulls.get(job_id)
                    if entry is not None:
                        entry["status"] = "error"
                        entry["error"] = f"Unexpected failure: {exc}"
                        entry["finished_at"] = time.monotonic()
                broker.publish(GLOBAL_CHANNEL, "job_progress", {
                    "kind": "pull", "id": job_id, "status": "error",
                    "error": f"Unexpected failure: {exc}",
                })
            else:
                run = db.get_ocr_run(job_id)
                db.fail_ocr_run(job_id, f"Unexpected failure: {exc}")
                if run is not None:
                    db.set_document_status(
                        run["doc_id"], "error", f"Unexpected failure: {exc}")
                    db.reactivate_best_run(run["doc_id"])
                    broker.publish(run["doc_id"], "error",
                                   {"message": str(exc), "run_id": job_id})
        finally:
            _queue.task_done()
            broker.publish(GLOBAL_CHANNEL, "job_finished",
                           {"kind": kind, "id": job_id})


def _process(run_id: int) -> None:
    run = db.get_ocr_run(run_id)
    if run is None or run["status"] != "queued":
        return
    doc_id = run["doc_id"]
    doc = db.get_document(doc_id)
    if doc is None:
        return

    base = doc_dir(doc_id)
    pages_dir = base / "pages"
    thumbs_dir = base / "thumbs"
    pages_dir.mkdir(parents=True, exist_ok=True)
    thumbs_dir.mkdir(parents=True, exist_ok=True)
    original = base / f"original{doc['ext']}"

    log_file, log_line = _log_writer(doc_id)

    # dpi is stored on the run, but older/degenerate rows can have it
    # NULL; fall back to the document's own dpi rather than passing None
    # into cached_render/render_pdf (finding 10 — a NULL dpi there dies
    # as an unhandled TypeError).
    dpi = run["dpi"] or doc["dpi"]

    def emit(kind: str, payload: dict) -> None:
        payload = dict(payload, run_id=run_id)
        # Written keyed by run_id, never through the doc-keyed compat
        # setters (db.set_page_count/set_page_status): those resolve the
        # target run via documents.active_run_id, which can already point
        # at a *different* run by the time this one's events land (e.g. a
        # second new-run request that raced in between) — see finding 1.
        if kind == "page_count":
            db.set_document_page_count(doc_id, payload["total"])
            db.init_run_pages(run_id, payload["total"])
        elif kind == "page_rendered":
            db.set_run_page_status(run_id, payload["page"], "rendered")
        if kind == "log":
            log_line(payload["msg"])
        elif kind == "progress":
            log_line(f"{payload['phase']}: page {payload['current']}"
                     f"/{payload['total']}")
            # Coarse (page-granularity) progress only — no stream chunks
            # on the global channel — so the Jobs page can show the
            # running row's phase/page without subscribing per-document
            # (finding 1b).
            broker.publish(GLOBAL_CHANNEL, "job_progress", {
                "kind": "ocr", "id": run_id, "doc_id": doc_id,
                "phase": payload.get("phase"), "current": payload.get("current"),
                "total": payload.get("total"),
            })
        elif kind == "page_done":
            log_line(f"page {payload['page']}/{payload['total']} finished"
                     f" ({payload['status']}, {len(payload['text'])} chars)")
        broker.publish(doc_id, kind, payload)

    # Run totals are the sum of whatever per-page stats actually carried
    # token counts (Tesseract pages never do); None if none did, rather
    # than a misleading 0.
    prompt_total = 0
    eval_total = 0
    saw_tokens = False

    def page_done(page_no: int, status: str, text: str, stats: dict,
                  ms: int | None) -> None:
        nonlocal prompt_total, eval_total, saw_tokens
        prompt_tokens = (stats or {}).get("prompt_tokens")
        eval_tokens = (stats or {}).get("eval_tokens")
        if prompt_tokens is not None:
            prompt_total += prompt_tokens
            saw_tokens = True
        if eval_tokens is not None:
            eval_total += eval_tokens
            saw_tokens = True
        db.set_run_page(run_id, page_no, status, text,
                        prompt_tokens, eval_tokens, ms)

    job = ("ocr", run_id)
    cancelled = lambda: _is_cancelled(job)
    render_ms: int | None = None
    ocr_ms: int | None = None
    ocr_started: float | None = None
    started = time.monotonic()

    def partial_metrics() -> tuple[int | None, int | None, int | None]:
        """(render_ms, ocr_ms-so-far, total_ms-so-far) for an error/cancel
        branch — finding 5: a stopped run's partial numbers are exactly
        the datum a model-testing bench wants, not something to discard."""
        ocr_so_far = (round((time.monotonic() - ocr_started) * 1000)
                     if ocr_started is not None else None)
        total_so_far = round((time.monotonic() - started) * 1000)
        return render_ms, ocr_so_far, total_so_far

    try:
        db.set_run_status(run_id, "rendering")
        db.set_document_status(doc_id, "rendering")
        broker.publish(doc_id, "status",
                       {"status": "rendering", "run_id": run_id})
        emit("log", {"msg": f"Starting document {doc['original_name']}"
                            f" (run #{run_id}, model {run['model']})"})

        if doc["ext"] in config.PDF_EXTENSIONS:
            cached_count = ocr_service.cached_render(pages_dir, thumbs_dir, dpi)
            if cached_count is not None:
                log_line("reusing rendered pages")
                image_paths = [pages_dir / f"page_{n:04d}.png"
                               for n in range(1, cached_count + 1)]
                emit("page_count", {"total": cached_count})
                for n in range(1, cached_count + 1):
                    emit("page_rendered", {"page": n, "total": cached_count})
            else:
                t0 = time.monotonic()
                image_paths = ocr_service.render_pdf(
                    original, dpi, pages_dir, thumbs_dir, emit, cancelled
                )
                render_ms = round((time.monotonic() - t0) * 1000)
        else:
            t0 = time.monotonic()
            db.set_document_page_count(doc_id, 1)
            db.init_run_pages(run_id, 1)
            image_paths = ocr_service.prepare_image(
                original, pages_dir, thumbs_dir, emit
            )
            render_ms = round((time.monotonic() - t0) * 1000)

        db.set_run_status(run_id, "ocr")
        db.set_document_status(doc_id, "ocr")
        broker.publish(doc_id, "status", {"status": "ocr", "run_id": run_id})

        ocr_started = time.monotonic()
        page_texts = ocr_service.recognize_images(
            run["model"], image_paths, emit, page_done, cancelled,
            lambda c: _register_client(job, c), langs=run["langs"],
        )
        ocr_ms = round((time.monotonic() - ocr_started) * 1000)

        emit("log", {"msg": "Saving combined markdown..."})
        ocr_service.save_markdown_atomic(
            base / "result.md", "\n\n".join(page_texts)
        )
        total_ms = round((time.monotonic() - started) * 1000)
        db.finish_ocr_run(
            run_id,
            prompt_tokens=prompt_total if saw_tokens else None,
            eval_tokens=eval_total if saw_tokens else None,
            render_ms=render_ms, ocr_ms=ocr_ms, total_ms=total_ms,
        )
        db.set_document_status(doc_id, "done")
        broker.publish(doc_id, "done",
                       {"page_count": len(page_texts), "run_id": run_id})
        emit("log", {"msg": "Done."})
    except ocr_service.OCRCancelled:
        log_line("Stopped by user")
        if db.get_document(doc_id) is not None:
            r_ms, o_ms, t_ms = partial_metrics()
            db.record_run_metrics(
                run_id, prompt_tokens=prompt_total if saw_tokens else None,
                eval_tokens=eval_total if saw_tokens else None,
                render_ms=r_ms, ocr_ms=o_ms, total_ms=t_ms,
            )
            db.set_run_status(run_id, "cancelled", "Stopped by user")
            db.set_document_status(doc_id, "error", "Stopped by user")
            db.reactivate_best_run(doc_id)
            broker.publish(doc_id, "error",
                           {"message": "Stopped by user", "run_id": run_id})
    except ocr_service.OCRServiceError as exc:
        log_line(f"ERROR: {exc}")
        r_ms, o_ms, t_ms = partial_metrics()
        db.record_run_metrics(
            run_id, prompt_tokens=prompt_total if saw_tokens else None,
            eval_tokens=eval_total if saw_tokens else None,
            render_ms=r_ms, ocr_ms=o_ms, total_ms=t_ms,
        )
        db.fail_ocr_run(run_id, str(exc))
        db.set_document_status(doc_id, "error", str(exc))
        db.reactivate_best_run(doc_id)
        broker.publish(doc_id, "error",
                       {"message": str(exc), "run_id": run_id})
    finally:
        log_file.close()
        _clear_cancel(job)
        broker.clear(doc_id)
        # A delete-while-running removes the DB row; sweep any files the
        # in-flight job recreated after the route's rmtree.
        if db.get_document(doc_id) is None:
            import shutil
            shutil.rmtree(base, ignore_errors=True)


def _process_summary(summary_id: int) -> None:
    row = db.get_summary(summary_id)
    if row is None or row["status"] != "queued":
        return
    doc_id = row["doc_id"]
    doc = db.get_document(doc_id)
    if doc is None:
        db.delete_summary(summary_id)
        return

    model = row["model"]
    job = ("summary", summary_id)
    cancelled = lambda: _is_cancelled(job)
    log_file, log_line = _log_writer(doc_id)

    # F13: _process_summary published nothing on the global channel, so
    # a running summary's Jobs-page row looked dead. summarizer.summarize
    # has no page-granularity phase the way OCR does, so cumulative
    # streamed chars stands in for progress — throttled to roughly 1/s,
    # same rate/reasoning as _process's own page-progress emit (finding
    # 1b: no raw per-chunk spam on the channel every open Jobs/document
    # page shares).
    chars_so_far = 0
    # -inf, not 0.0: guarantees the first chunk always publishes
    # immediately (real time.monotonic() values are large/uptime-based,
    # so 0.0 happened to work by coincidence, not by construction).
    last_progress_emit = float("-inf")

    def emit(kind: str, payload: dict) -> None:
        nonlocal chars_so_far, last_progress_emit
        if kind == "log":
            log_line(f"Summary #{summary_id} [{model}]: {payload['msg']}")
            broker.publish(doc_id, "log", payload)
            return
        if kind == "summary_chunk":
            chars_so_far += len(payload.get("text") or "")
            now = time.monotonic()
            if now - last_progress_emit >= 1.0:
                last_progress_emit = now
                broker.publish(GLOBAL_CHANNEL, "job_progress", {
                    "kind": "summary", "id": summary_id, "doc_id": doc_id,
                    "phase": "summarizing", "chars": chars_so_far,
                })
        broker.publish(doc_id, kind, {"id": summary_id, **payload})

    try:
        source, pages, chars = db.profile_source(doc_id)
        if not pages:
            raise ocr_service.OCRServiceError(
                "No extracted text yet — run OCR on this document first.")
        db.set_summary_running(
            summary_id, summarizer.format_pages(pages), chars)
        emit("summary_status", {"status": "running", "model": model,
                                "source_pages": summarizer.format_pages(pages),
                                "source_chars": chars})
        emit("log", {"msg": f"Reading page(s) {summarizer.format_pages(pages)} "
                            f"({chars} chars), style '{row['preset']}'."})

        messages = summarizer.build_messages(
            row["preset"], row["instruction"], doc["original_name"],
            pages, source, row["output_language"])
        text, thinking, stats = summarizer.summarize(
            model, messages, emit, cancelled)

        db.finish_summary(summary_id, text, thinking, stats)
        emit("log", {"msg": "Summary complete."})
        emit("summary_done",
             {"summary": summarizer.summary_payload(db.get_summary(summary_id))})
    except ocr_service.OCRCancelled:
        log_line(f"Summary #{summary_id} [{model}]: stopped by user")
        db.fail_summary(summary_id, "Stopped by user")
        broker.publish(doc_id, "summary_error",
                       {"id": summary_id, "message": "Stopped by user"})
    except ocr_service.OCRServiceError as exc:
        log_line(f"Summary #{summary_id} [{model}] ERROR: {exc}")
        db.fail_summary(summary_id, str(exc))
        broker.publish(doc_id, "summary_error",
                       {"id": summary_id, "message": str(exc)})
    finally:
        log_file.close()
        _clear_cancel(job)


def _process_pull(model: str) -> None:
    """Stream a Settings-page model pull through the same worker queue as
    OCR/summary jobs. Progress (``status``/``completed``/``total`` from
    Ollama's own progress dicts) is throttled onto the global channel at
    roughly 1/s or on a whole-percent change — a raw pull stream can emit
    far faster than that, and every open Jobs/Settings page shares this
    one channel.

    Stop is supported the same cheap way OCR/summary Stop is: the client
    is registered so ``request_cancel_pull`` can force-close its
    connection; a request blocked in the model registry's own read loop
    notices the closed socket and this loop's own ``_is_cancelled`` check
    (reached between chunks) raises promptly otherwise.
    """
    with _pull_lock:
        entry = _pulls.get(model)
        if entry is None or entry["status"] != "queued":
            return
        entry["status"] = "running"

    job = ("pull", model)
    last_emit = 0.0
    last_pct = -1

    def publish_progress(status: str, completed: int, total: int,
                         error: str | None = None) -> None:
        payload = {"kind": "pull", "id": model, "status": status,
                  "completed": completed, "total": total}
        if error is not None:
            payload["error"] = error
        broker.publish(GLOBAL_CHANNEL, "job_progress", payload)

    try:
        # A generous, pull-specific idle timeout (finding 2):
        # MODEL_LIST_TIMEOUT (10s) is meant for a quick `list()` round
        # trip, not a multi-GB download whose sha256-verify/manifest
        # phases can go well past 10s without emitting a single chunk —
        # that would abort a pull right near the end.
        client = ollama.Client(host=db.effective_ollama_url(),
                               timeout=config.MODEL_PULL_IDLE_TIMEOUT)
        _register_client(job, client)
        # F8: a pull is a multi-GB download that must never proceed with
        # another model still resident — same eviction the OCR/summary
        # paths do before their own first request (ocr_service.
        # recognize_images / summarizer.summarize), just before this
        # loop's first request instead of before a recognize/summarize
        # call. ``keep=model`` mirrors that call shape even though a
        # pull does not itself load the model into inference RAM.
        ocr_service.unload_other_models(client, model)
        for chunk in client.pull(model, stream=True):
            if _is_cancelled(job):
                raise ocr_service.OCRCancelled("Cancelled by user")
            status = getattr(chunk, "status", None) or ""
            total = getattr(chunk, "total", None) or 0
            completed = getattr(chunk, "completed", None) or 0
            with _pull_lock:
                entry["message"] = status
                entry["completed"] = completed
                entry["total"] = total
            pct = int(completed * 100 / total) if total else -1
            now = time.monotonic()
            if now - last_emit >= 1.0 or pct != last_pct:
                last_emit, last_pct = now, pct
                publish_progress(status, completed, total)
        with _pull_lock:
            entry["status"] = "done"
            entry["finished_at"] = time.monotonic()
        ocr_service.invalidate_capabilities(model)
        publish_progress("done", entry["completed"], entry["total"])
    except ocr_service.OCRCancelled:
        with _pull_lock:
            entry["status"] = "cancelled"
            entry["finished_at"] = time.monotonic()
        publish_progress("cancelled", entry["completed"], entry["total"])
    except Exception as exc:
        if _is_cancelled(job):
            # A force-closed connection from request_cancel_pull surfaces
            # as a transport error, not OCRCancelled — report it as the
            # cancellation it actually is.
            with _pull_lock:
                entry["status"] = "cancelled"
                entry["finished_at"] = time.monotonic()
            publish_progress("cancelled", entry["completed"], entry["total"])
        else:
            with _pull_lock:
                entry["status"] = "error"
                entry["error"] = str(exc)
                entry["finished_at"] = time.monotonic()
            publish_progress("error", entry["completed"], entry["total"], str(exc))
    finally:
        _clear_cancel(job)


