"""Single background OCR worker: FIFO queue of document ids.

One document processes at a time — the OCR model saturates all four Pi
cores, so concurrency would only slow every job down. State transitions
and page texts are persisted to SQLite as they happen; live events fan
out through the EventBroker for SSE clients.
"""

from __future__ import annotations

import queue
import threading
from datetime import datetime

import config
import db
import ocr_service
import summarizer
from events import broker

# Jobs are (kind, id): ("doc", doc_id) for OCR, ("summary", summary_id).
# One queue for both — Ollama runs one model at a time on this box.
_queue: queue.Queue[tuple[str, int]] = queue.Queue()
_started = threading.Event()
_cancel_lock = threading.Lock()
_cancelled: set[tuple[str, int]] = set()
_active_clients: dict[tuple[str, int], object] = {}


def enqueue(doc_id: int) -> None:
    _queue.put(("doc", doc_id))


enqueue_doc = enqueue


def enqueue_summary(summary_id: int) -> None:
    _queue.put(("summary", summary_id))


def _request_cancel(job: tuple[str, int]) -> None:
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


def request_cancel(doc_id: int) -> None:
    """Ask the worker to abandon this doc, interrupting Ollama if blocked."""
    _request_cancel(("doc", doc_id))


def request_cancel_summary(summary_id: int) -> None:
    _request_cancel(("summary", summary_id))


def _register_client(job: tuple[str, int], client) -> None:
    with _cancel_lock:
        _active_clients[job] = client


def _is_cancelled(job: tuple[str, int]) -> bool:
    with _cancel_lock:
        return job in _cancelled


def _clear_cancel(job: tuple[str, int]) -> None:
    with _cancel_lock:
        _cancelled.discard(job)
        _active_clients.pop(job, None)


def start_worker() -> None:
    """Start the worker thread exactly once per process."""
    if _started.is_set():
        return
    _started.set()
    db.init_db()
    db.requeue_stale_summaries()
    for doc_id in db.requeue_stale():
        enqueue_doc(doc_id)
    thread = threading.Thread(target=_run, name="ocr-worker", daemon=True)
    thread.start()


def doc_dir(doc_id: int):
    return config.STORAGE_DIR / str(doc_id)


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


def _run() -> None:
    while True:
        kind, job_id = _queue.get()
        # A cancel flag set while nothing was running would otherwise
        # survive here and abort this job the moment it starts; a freshly
        # dequeued job always begins uncancelled.
        _clear_cancel((kind, job_id))
        try:
            # A Stop abandons its Ollama request rather than killing it;
            # let it drain before this job loads another model.
            ocr_service.wait_for_abandoned()
            if kind == "summary":
                _process_summary(job_id)
            else:
                _process(job_id)
        except Exception as exc:  # last-resort guard: worker must survive
            if kind == "summary":
                db.fail_summary(job_id, f"Unexpected failure: {exc}")
                row = db.get_summary(job_id)
                if row is not None:
                    broker.publish(row["doc_id"], "summary_error",
                                   {"id": job_id, "message": str(exc)})
            else:
                db.set_status(job_id, "error", f"Unexpected failure: {exc}")
                broker.publish(job_id, "error", {"message": str(exc)})
        finally:
            _queue.task_done()


def _process(doc_id: int) -> None:
    doc = db.get_document(doc_id)
    if doc is None or doc["status"] not in ("queued",):
        return

    base = doc_dir(doc_id)
    pages_dir = base / "pages"
    thumbs_dir = base / "thumbs"
    pages_dir.mkdir(parents=True, exist_ok=True)
    thumbs_dir.mkdir(parents=True, exist_ok=True)
    original = base / f"original{doc['ext']}"

    log_file, log_line = _log_writer(doc_id)

    def emit(kind: str, payload: dict) -> None:
        if kind == "page_count":
            db.set_page_count(doc_id, payload["total"])
        elif kind == "page_rendered":
            db.set_page_status(doc_id, payload["page"], "rendered")
        if kind == "log":
            log_line(payload["msg"])
        elif kind == "progress":
            log_line(f"{payload['phase']}: page {payload['current']}"
                     f"/{payload['total']}")
        elif kind == "page_done":
            log_line(f"page {payload['page']}/{payload['total']} finished"
                     f" ({payload['status']}, {len(payload['text'])} chars)")
        broker.publish(doc_id, kind, payload)

    def page_done(page_no: int, status: str, text: str) -> None:
        db.set_page_text(doc_id, page_no, status, text)

    job = ("doc", doc_id)
    cancelled = lambda: _is_cancelled(job)
    try:
        db.set_status(doc_id, "rendering")
        broker.publish(doc_id, "status", {"status": "rendering"})
        emit("log", {"msg": f"Starting document {doc['original_name']}"})

        if doc["ext"] in config.PDF_EXTENSIONS:
            image_paths = ocr_service.render_pdf(
                original, doc["dpi"], pages_dir, thumbs_dir, emit, cancelled
            )
        else:
            db.set_page_count(doc_id, 1)
            image_paths = ocr_service.prepare_image(
                original, pages_dir, thumbs_dir, emit
            )

        db.set_status(doc_id, "ocr")
        broker.publish(doc_id, "status", {"status": "ocr"})

        page_texts = ocr_service.recognize_images(
            doc["model"], image_paths, emit, page_done, cancelled,
            lambda c: _register_client(job, c),
        )

        emit("log", {"msg": "Saving combined markdown..."})
        ocr_service.save_markdown_atomic(
            base / "result.md", "\n\n".join(page_texts)
        )
        db.set_status(doc_id, "done")
        broker.publish(doc_id, "done", {"page_count": len(page_texts)})
        emit("log", {"msg": "Done."})
    except ocr_service.OCRCancelled:
        log_line("Stopped by user")
        if db.get_document(doc_id) is not None:
            db.set_status(doc_id, "error", "Stopped by user")
            broker.publish(doc_id, "error", {"message": "Stopped by user"})
    except ocr_service.OCRServiceError as exc:
        log_line(f"ERROR: {exc}")
        db.set_status(doc_id, "error", str(exc))
        broker.publish(doc_id, "error", {"message": str(exc)})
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

    def emit(kind: str, payload: dict) -> None:
        if kind == "log":
            log_line(f"Summary #{summary_id} [{model}]: {payload['msg']}")
            broker.publish(doc_id, "log", payload)
            return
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
            pages, source)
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


