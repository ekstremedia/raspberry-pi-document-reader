"""HTTP surface: pages, uploads, images, results, and the SSE stream."""

from __future__ import annotations

import json
import queue
import shutil

from flask import (
    Blueprint, Response, abort, jsonify, redirect, render_template,
    request, send_file, url_for,
)
from werkzeug.utils import secure_filename

import config
import db
import ocr_service
import worker
from events import broker

bp = Blueprint("main", __name__)


@bp.get("/")
def index():
    return render_template(
        "index.html",
        documents=db.list_documents(),
        dpi_options=config.DPI_OPTIONS,
        default_dpi=config.DEFAULT_DPI,
    )


@bp.get("/api/models")
def api_models():
    models = []
    try:
        models = ocr_service.list_models()
    except ocr_service.OCRServiceError:
        pass
    entries = [
        {"id": m, "label": m + (" (default)" if m == config.DEFAULT_MODEL else ""),
         "default": m == config.DEFAULT_MODEL}
        for m in models
    ]
    if ocr_service.tesseract_available():
        entries.append({
            "id": config.TESSERACT_MODEL_ID,
            "label": "Tesseract (fast, no tables)",
            "default": False,
        })
    return jsonify({"models": entries})


@bp.get("/api/docs")
def api_docs():
    docs = [
        {
            "id": d["id"],
            "name": d["original_name"],
            "status": d["status"],
            "page_count": d["page_count"],
            "pages_done": d["pages_done"],
            "model": d["model"],
            "created_at": d["created_at"],
        }
        for d in db.list_documents()
    ]
    return jsonify({"documents": docs})


def _wants_json() -> bool:
    return request.accept_mimetypes.best == "application/json"


@bp.post("/upload")
def upload():
    def fail(message, status=400):
        if _wants_json():
            return jsonify({"error": message}), status
        abort(status, message)

    file = request.files.get("file")
    if file is None or not file.filename:
        return fail("No file uploaded.")
    name = secure_filename(file.filename) or "document"
    ext = ("." + name.rsplit(".", 1)[-1].lower()) if "." in name else ""
    if ext not in config.SUPPORTED_EXTENSIONS:
        supported = ", ".join(sorted(config.SUPPORTED_EXTENSIONS))
        return fail(f"Unsupported file type {ext!r}. Supported: {supported}")

    model = request.form.get("model") or config.DEFAULT_MODEL
    try:
        dpi = int(request.form.get("dpi") or config.DEFAULT_DPI)
    except ValueError:
        dpi = config.DEFAULT_DPI
    if dpi not in config.DPI_OPTIONS:
        dpi = config.DEFAULT_DPI

    doc_id = db.create_document(name, ext, model, dpi)
    base = worker.doc_dir(doc_id)
    base.mkdir(parents=True, exist_ok=True)
    file.save(base / f"original{ext}")
    worker.enqueue(doc_id)

    if _wants_json():
        return jsonify({"id": doc_id,
                        "url": url_for("main.document", doc_id=doc_id)})
    return redirect(url_for("main.document", doc_id=doc_id), code=303)


def _get_doc_or_404(doc_id: int):
    doc = db.get_document(doc_id)
    if doc is None:
        abort(404)
    return doc


@bp.get("/doc/<int:doc_id>")
def document(doc_id):
    doc = _get_doc_or_404(doc_id)
    ahead = db.queue_ahead(doc_id) if doc["status"] == "queued" else 0
    return render_template(
        "document.html", doc=doc, pages=db.get_pages(doc_id),
        queue_ahead=ahead,
    )


@bp.get("/doc/<int:doc_id>/events")
def events(doc_id):
    _get_doc_or_404(doc_id)

    def sse(event: str, data: dict) -> str:
        return f"event: {event}\ndata: {json.dumps(data)}\n\n"

    def generate():
        q = broker.subscribe(doc_id)
        try:
            doc = db.get_document(doc_id)
            live = broker.live_state(doc_id)
            log_path = worker.doc_dir(doc_id) / "log.txt"
            log_tail = []
            if log_path.exists():
                try:
                    log_tail = log_path.read_text(
                        encoding="utf-8").splitlines()[-50:]
                except OSError:
                    pass
            snapshot = {
                "log_tail": log_tail,
                "doc": {
                    "id": doc["id"],
                    "status": doc["status"],
                    "error": doc["error"],
                    "page_count": doc["page_count"],
                    "model": doc["model"],
                },
                "pages": [
                    {"page_no": p["page_no"], "status": p["status"],
                     "has_text": bool(p["text"])}
                    for p in db.get_pages(doc_id)
                ],
                "live": live or None,
                "queue_ahead": (db.queue_ahead(doc_id)
                                if doc["status"] == "queued" else 0),
            }
            yield sse("snapshot", snapshot)
            if doc["status"] in ("done", "error"):
                return
            while True:
                try:
                    kind, payload = q.get(timeout=config.HEARTBEAT_SECONDS)
                except queue.Empty:
                    yield ": ping\n\n"
                    continue
                yield sse(kind, payload)
                if kind in ("done", "error", "deleted"):
                    return
        finally:
            broker.unsubscribe(doc_id, q)

    return Response(
        generate(),
        mimetype="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


def _send_page_file(doc_id: int, subdir: str, page_no: int):
    path = worker.doc_dir(doc_id) / subdir / f"page_{page_no:04d}.png"
    if not path.exists():
        abort(404)
    response = send_file(path, mimetype="image/png")
    response.headers["Cache-Control"] = "private, max-age=31536000, immutable"
    return response


@bp.get("/doc/<int:doc_id>/page/<int:page_no>.png")
def page_image(doc_id, page_no):
    return _send_page_file(doc_id, "pages", page_no)


@bp.get("/doc/<int:doc_id>/thumb/<int:page_no>.png")
def page_thumb(doc_id, page_no):
    return _send_page_file(doc_id, "thumbs", page_no)


@bp.get("/doc/<int:doc_id>/page/<int:page_no>/text")
def page_text(doc_id, page_no):
    _get_doc_or_404(doc_id)
    page = db.get_page(doc_id, page_no)
    if page is None:
        abort(404)
    return jsonify({"page": page["page_no"], "status": page["status"],
                    "text": page["text"] or ""})


@bp.get("/doc/<int:doc_id>/log")
def doc_log(doc_id):
    doc = _get_doc_or_404(doc_id)
    path = worker.doc_dir(doc_id) / "log.txt"
    if request.args.get("raw") == "1":
        if not path.exists():
            return Response("", mimetype="text/plain")
        response = send_file(path, mimetype="text/plain", max_age=0)
        response.headers["Cache-Control"] = "no-store"
        return response
    return render_template(
        "logs.html", doc=doc,
        active=doc["status"] in ("queued", "rendering", "ocr"),
    )


@bp.get("/doc/<int:doc_id>/result.md")
def result_md(doc_id):
    doc = _get_doc_or_404(doc_id)
    path = worker.doc_dir(doc_id) / "result.md"
    if not path.exists():
        abort(404)
    as_attachment = request.args.get("download") == "1"
    stem = doc["original_name"].rsplit(".", 1)[0]
    return send_file(
        path, mimetype="text/markdown", as_attachment=as_attachment,
        download_name=f"{stem}_extracted.md",
    )


@bp.post("/doc/<int:doc_id>/retry")
def retry(doc_id):
    doc = _get_doc_or_404(doc_id)
    if doc["status"] not in ("done", "error"):
        abort(409, "Document is still processing — stop it first.")
    db.reset_for_retry(doc_id, request.form.get("model") or None)
    worker.enqueue(doc_id)
    return redirect(url_for("main.document", doc_id=doc_id), code=303)


@bp.post("/doc/<int:doc_id>/stop")
def stop(doc_id):
    doc = _get_doc_or_404(doc_id)
    if doc["status"] == "queued":
        # Not picked up yet: mark terminal directly; the worker skips
        # anything no longer 'queued' when it pops the id.
        db.set_status(doc_id, "error", "Stopped by user")
        broker.publish(doc_id, "error", {"message": "Stopped by user"})
    elif doc["status"] in ("rendering", "ocr"):
        worker.request_cancel(doc_id)
    return redirect(url_for("main.document", doc_id=doc_id), code=303)


@bp.post("/doc/<int:doc_id>/delete")
def delete(doc_id):
    doc = _get_doc_or_404(doc_id)
    if doc["status"] in ("rendering", "ocr"):
        worker.request_cancel(doc_id)
    db.delete_document(doc_id)
    shutil.rmtree(worker.doc_dir(doc_id), ignore_errors=True)
    broker.publish(doc_id, "deleted", {})
    if _wants_json():
        return jsonify({"ok": True})
    return redirect(url_for("main.index"), code=303)
