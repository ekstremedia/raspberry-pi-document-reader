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
from events import broker

_queue: queue.Queue[int] = queue.Queue()
_started = threading.Event()
_cancel_lock = threading.Lock()
_cancelled: set[int] = set()
_active_clients: dict[int, object] = {}


def enqueue(doc_id: int) -> None:
    _queue.put(doc_id)


def request_cancel(doc_id: int) -> None:
    """Ask the worker to abandon this doc, interrupting Ollama if blocked."""
    with _cancel_lock:
        _cancelled.add(doc_id)
        client = _active_clients.get(doc_id)
    if client is not None:
        # Force-close the HTTP connection: unblocks a request stuck in the
        # model's silent prefill (no tokens = no cancel checkpoints) and
        # makes Ollama abort the generation server-side.
        try:
            client._client.close()
        except Exception:
            pass


def _register_client(doc_id: int, client) -> None:
    with _cancel_lock:
        _active_clients[doc_id] = client


def _is_cancelled(doc_id: int) -> bool:
    with _cancel_lock:
        return doc_id in _cancelled


def _clear_cancel(doc_id: int) -> None:
    with _cancel_lock:
        _cancelled.discard(doc_id)


def start_worker() -> None:
    """Start the worker thread exactly once per process."""
    if _started.is_set():
        return
    _started.set()
    db.init_db()
    for doc_id in db.requeue_stale():
        _queue.put(doc_id)
    thread = threading.Thread(target=_run, name="ocr-worker", daemon=True)
    thread.start()


def doc_dir(doc_id: int):
    return config.STORAGE_DIR / str(doc_id)


def _run() -> None:
    while True:
        doc_id = _queue.get()
        try:
            _process(doc_id)
        except Exception as exc:  # last-resort guard: worker must survive
            db.set_status(doc_id, "error", f"Unexpected failure: {exc}")
            broker.publish(doc_id, "error", {"message": str(exc)})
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

    log_file = open(base / "log.txt", "a", encoding="utf-8")

    def log_line(message: str) -> None:
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        log_file.write(f"[{stamp}] {message}\n")
        log_file.flush()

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

    cancelled = lambda: _is_cancelled(doc_id)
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
            lambda c: _register_client(doc_id, c),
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
        _clear_cancel(doc_id)
        with _cancel_lock:
            _active_clients.pop(doc_id, None)
        broker.clear(doc_id)
        # A delete-while-running removes the DB row; sweep any files the
        # in-flight job recreated after the route's rmtree.
        if db.get_document(doc_id) is None:
            import shutil
            shutil.rmtree(base, ignore_errors=True)
