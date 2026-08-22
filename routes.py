"""HTTP surface: pages, uploads, images, results, and the SSE stream."""

from __future__ import annotations

import json
import queue
import re
import shutil
from datetime import datetime

from flask import (
    Blueprint, Response, abort, jsonify, redirect, render_template,
    request, send_file, url_for,
)
from werkzeug.utils import secure_filename

import config
import db
import ocr_service
import summarizer
import worker
from events import GLOBAL_CHANNEL, broker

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
    """OCR engines by default; ``?kind=text`` lists summary-capable models."""
    if request.args.get("kind") == "text":
        try:
            models = summarizer.list_text_models()
        except ocr_service.OCRServiceError:
            models = []
        for index, model in enumerate(models):
            bits = [model["id"]]
            if model["size_gb"]:
                bits.append(f"{model['size_gb']} GB")
            if model["thinking"]:
                bits.append("reasoning")
            model["label"] = " · ".join(bits)
            model["default"] = index == 0
        return jsonify({"models": models})

    try:
        models = ocr_service.list_models()
    except ocr_service.OCRServiceError:
        models = []
    entries = []
    if ocr_service.tesseract_available():
        entries.append({
            "id": config.TESSERACT_MODEL_ID,
            "label": "Tesseract — fast (no tables)",
        })
    entries.extend({"id": m, "label": m} for m in models)
    for entry in entries:
        entry["default"] = entry["id"] == config.DEFAULT_MODEL
        if entry["default"]:
            entry["label"] += " (default)"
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

    model = request.form.get("model") or db.effective_default_model()
    try:
        dpi = int(request.form.get("dpi") or db.effective_default_dpi())
    except ValueError:
        dpi = db.effective_default_dpi()
    if dpi not in config.DPI_OPTIONS:
        dpi = db.effective_default_dpi()

    doc_id = db.create_document(name, ext, model, dpi)
    base = worker.doc_dir(doc_id)
    base.mkdir(parents=True, exist_ok=True)
    file.save(base / f"original{ext}")

    engine = "tesseract" if model == config.TESSERACT_MODEL_ID else "ollama"
    langs = db.effective_tesseract_langs() if engine == "tesseract" else None
    run_id = db.create_ocr_run_and_activate(doc_id, engine, model, dpi, langs)
    if run_id is None:
        # doc_id is freshly minted above and unreachable by any other
        # request until this one returns, so this should be unreachable
        # in practice; guard anyway rather than enqueue a run that was
        # never actually activated.
        return fail("Could not start this document — please try again.", 500)
    worker.enqueue_run(run_id)

    if _wants_json():
        return jsonify({"id": doc_id,
                        "url": url_for("main.document", doc_id=doc_id)})
    return redirect(url_for("main.document", doc_id=doc_id), code=303)


def _get_doc_or_404(doc_id: int):
    doc = db.get_document(doc_id)
    if doc is None:
        abort(404)
    return doc


def _elapsed(started: str | None, finished: str | None) -> str | None:
    """Human OCR duration from the two SQLite UTC timestamps."""
    if not started or not finished:
        return None
    fmt = "%Y-%m-%d %H:%M:%S"
    try:
        seconds = int((datetime.strptime(finished, fmt)
                       - datetime.strptime(started, fmt)).total_seconds())
    except ValueError:
        return None
    if seconds < 0:
        return None
    if seconds < 60:
        return f"{seconds} s"
    if seconds < 3600:
        return f"{seconds // 60} min {seconds % 60} s"
    return f"{seconds // 3600} h {(seconds % 3600) // 60} min"


@bp.get("/doc/<int:doc_id>")
def document(doc_id):
    doc = _get_doc_or_404(doc_id)
    ahead = db.queue_ahead(doc_id) if doc["status"] == "queued" else 0
    return render_template(
        "document.html", doc=doc, pages=db.get_pages(doc_id),
        queue_ahead=ahead, queue_paused=db.effective_queue_paused(),
        has_active_summary=db.has_active_summary(doc_id),
        ocr_elapsed=_elapsed(doc["started_at"], doc["finished_at"]),
        presets=config.SUMMARY_PRESETS,
        default_preset=config.DEFAULT_SUMMARY_PRESET,
        profile_pages=config.SUMMARY_PROFILE_PAGES,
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
            live_summaries = (live or {}).get("summaries") or {}
            snapshot = {
                "log_tail": log_tail,
                "summaries": [
                    dict(summarizer.summary_payload(row),
                         live=live_summaries.get(row["id"]))
                    for row in db.list_summaries(doc_id)
                ],
                "runs": [dict(row) for row in db.list_ocr_runs(doc_id)],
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
                "queue_paused": db.effective_queue_paused(),
            }
            yield sse("snapshot", snapshot)

            def finished() -> bool:
                # Keep streaming past a finished document while a summary
                # is still queued or running against it.
                row = db.get_document(doc_id)
                if row is None:
                    return True
                return (row["status"] in ("done", "error")
                        and not db.has_active_summary(doc_id))

            if finished():
                return
            while True:
                try:
                    kind, payload = q.get(timeout=config.HEARTBEAT_SECONDS)
                except queue.Empty:
                    yield ": ping\n\n"
                    continue
                yield sse(kind, payload)
                if kind == "deleted":
                    return
                if kind in ("done", "error", "summary_done", "summary_error"):
                    if finished():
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


# ------------------------------------------------------------- summaries


@bp.get("/doc/<int:doc_id>/summaries")
def summaries(doc_id):
    _get_doc_or_404(doc_id)
    live = broker.live_state(doc_id).get("summaries") or {}
    return jsonify({"summaries": [
        dict(summarizer.summary_payload(row), live=live.get(row["id"]))
        for row in db.list_summaries(doc_id)
    ]})


@bp.post("/doc/<int:doc_id>/summarize")
def summarize(doc_id):
    _get_doc_or_404(doc_id)
    payload = request.get_json(silent=True) or request.form
    model = (payload.get("model") or "").strip()
    preset = (payload.get("preset") or config.DEFAULT_SUMMARY_PRESET).strip()
    instruction = (payload.get("instruction") or "").strip()

    if not model:
        return jsonify({"error": "Pick a model first."}), 400
    if preset not in config.SUMMARY_PRESETS:
        return jsonify({"error": f"Unknown summary style {preset!r}."}), 400
    _, pages, _ = db.profile_source(doc_id)
    if not pages:
        return jsonify({
            "error": "This document has no extracted text yet — "
                     "run OCR first."
        }), 409

    summary_id = db.create_summary(doc_id, model, preset, instruction)
    worker.enqueue_summary(summary_id)
    row = db.get_summary(summary_id)
    broker.publish(doc_id, "summary_status",
                   {"id": summary_id, "status": "queued", "model": model})
    return jsonify({"summary": summarizer.summary_payload(row)}), 201


def _get_summary_or_404(doc_id: int, summary_id: int):
    row = db.get_summary(summary_id)
    if row is None or row["doc_id"] != doc_id:
        abort(404)
    return row


@bp.post("/doc/<int:doc_id>/summary/<int:summary_id>/stop")
def stop_summary(doc_id, summary_id):
    row = _get_summary_or_404(doc_id, summary_id)
    if row["status"] == "queued":
        # Not picked up yet: the worker skips anything no longer 'queued'.
        db.fail_summary(summary_id, "Stopped by user")
        broker.publish(doc_id, "summary_error",
                       {"id": summary_id, "message": "Stopped by user"})
    elif row["status"] == "running":
        worker.request_cancel_summary(summary_id)
    return jsonify({"ok": True})


@bp.post("/doc/<int:doc_id>/summary/<int:summary_id>/delete")
def delete_summary(doc_id, summary_id):
    row = _get_summary_or_404(doc_id, summary_id)
    if row["status"] in ("queued", "running"):
        worker.request_cancel_summary(summary_id)
    db.delete_summary(summary_id)
    return jsonify({"ok": True})


@bp.get("/doc/<int:doc_id>/summary/<int:summary_id>.md")
def summary_md(doc_id, summary_id):
    doc = _get_doc_or_404(doc_id)
    row = _get_summary_or_404(doc_id, summary_id)
    if not row["text"]:
        abort(404)
    header = (
        f"# {doc['original_name']} — {summarizer.summary_payload(row)['preset_label']}\n\n"
        f"*Model: {row['model']} · pages {row['source_pages']} · "
        f"{row['created_at']}*\n\n"
    )
    stem = doc["original_name"].rsplit(".", 1)[0]
    safe_model = row["model"].replace(":", "-").replace("/", "-")
    return Response(
        header + row["text"] + "\n",
        mimetype="text/markdown",
        headers={"Content-Disposition":
                 f'attachment; filename="{stem}_{safe_model}_summary.md"'},
    )


_STILL_PROCESSING = "Document is still processing — stop it first."
# Tesseract langs argv whitelist ("nor+eng", "eng"): no shell is involved
# so this isn't an injection risk, but a typo'd or hostile value would
# otherwise reach `tesseract -l <value>` unexamined.
_LANGS_RE = re.compile(r"^[A-Za-z0-9+_-]+$")


def _conflict(doc_id, message):
    """409 for new_run — JSON body for JSON callers, matching upload()'s
    _wants_json() convention instead of abort()'s HTML page."""
    if _wants_json():
        return jsonify({"error": message}), 409
    abort(409, message)


@bp.post("/doc/<int:doc_id>/runs")
def new_run(doc_id):
    """Start a fresh, independent OCR attempt on this document.

    Replaces the old destructive retry (which reset and reused a single
    run): every call inserts a brand-new ``ocr_runs`` row and moves
    ``active_run_id`` to it, so earlier runs and their recognized text
    are never touched.
    """
    doc = _get_doc_or_404(doc_id)
    if doc["status"] not in ("done", "error"):
        return _conflict(doc_id, _STILL_PROCESSING)
    payload = request.get_json(silent=True) or request.form
    model = (payload.get("model") or "").strip() or doc["model"]

    dpi_raw = payload.get("dpi")
    if dpi_raw not in (None, ""):
        try:
            dpi = int(dpi_raw)
        except (TypeError, ValueError):
            dpi = doc["dpi"]
        if dpi not in config.DPI_OPTIONS:
            dpi = doc["dpi"]
    else:
        dpi = doc["dpi"]

    engine = "tesseract" if model == config.TESSERACT_MODEL_ID else "ollama"
    langs_raw = (payload.get("langs") or "").strip()
    default_langs = db.effective_tesseract_langs() if engine == "tesseract" else None
    langs = langs_raw if langs_raw and _LANGS_RE.match(langs_raw) else default_langs

    # Conditioned atomically on the document still being done/error inside
    # create_ocr_run_and_activate — the check above is only a fast path
    # for the common case; a None here means someone else's concurrent
    # request already won (finding 1).
    run_id = db.create_ocr_run_and_activate(doc_id, engine, model, dpi, langs)
    if run_id is None:
        return _conflict(doc_id, _STILL_PROCESSING)
    worker.enqueue_run(run_id)
    broker.publish(doc_id, "status", {"status": "queued", "run_id": run_id})

    if _wants_json():
        return jsonify({"run": dict(db.get_ocr_run(run_id))}), 201
    return redirect(url_for("main.document", doc_id=doc_id), code=303)


@bp.post("/doc/<int:doc_id>/run/<int:run_id>/delete")
def delete_run(doc_id, run_id):
    """Delete one OCR run's record — mirrors ``delete_summary`` but,
    unlike it, refuses outright while the run is still active rather than
    cancelling it first: stopping a whole document's in-flight OCR from a
    single run's Delete button on the Jobs list would be surprising."""
    row = db.get_ocr_run(run_id)
    if row is None or row["doc_id"] != doc_id:
        abort(404)
    if row["status"] in ("queued", "rendering", "ocr"):
        return _conflict(doc_id, "Stop this run before deleting it.")
    result = db.delete_ocr_run(run_id)
    if result.get("reconciled"):
        worker.reconcile_deleted_run(result["doc_id"], result["promoted_run_id"])
    return jsonify({"ok": True})


@bp.post("/doc/<int:doc_id>/stop")
def stop(doc_id):
    doc = _get_doc_or_404(doc_id)
    run_id = doc["active_run_id"]
    if doc["status"] == "queued":
        # Not picked up yet: mark terminal directly; the worker skips
        # anything no longer 'queued' when it pops the id.
        if run_id is not None:
            db.set_run_status(run_id, "cancelled", "Stopped by user")
        db.set_document_status(doc_id, "error", "Stopped by user")
        # A queued-then-stopped run never produced anything; if this
        # document has an earlier successful run, show that again rather
        # than leaving active_run_id stuck on the one just cancelled
        # (finding 2).
        db.reactivate_best_run(doc_id)
        broker.publish(doc_id, "error",
                       {"message": "Stopped by user", "run_id": run_id})
    elif doc["status"] in ("rendering", "ocr"):
        if run_id is not None:
            worker.request_cancel_run(run_id)
    if _wants_json():
        return jsonify({"ok": True})
    return redirect(url_for("main.document", doc_id=doc_id), code=303)


@bp.post("/doc/<int:doc_id>/delete")
def delete(doc_id):
    doc = _get_doc_or_404(doc_id)
    if doc["status"] in ("rendering", "ocr") and doc["active_run_id"] is not None:
        worker.request_cancel_run(doc["active_run_id"])
    db.delete_document(doc_id)
    shutil.rmtree(worker.doc_dir(doc_id), ignore_errors=True)
    broker.publish(doc_id, "deleted", {})
    if _wants_json():
        return jsonify({"ok": True})
    return redirect(url_for("main.index"), code=303)


# ------------------------------------------------------------------ jobs


@bp.get("/jobs")
def jobs_page():
    return render_template("jobs.html", queue_paused=db.effective_queue_paused())


@bp.get("/api/jobs")
def api_jobs():
    return jsonify({
        "jobs": db.list_jobs(),
        "queue_paused": db.effective_queue_paused(),
    })


@bp.post("/api/queue/pause")
def api_queue_pause():
    worker.pause_queue()
    return jsonify({"ok": True, "queue_paused": True})


@bp.post("/api/queue/resume")
def api_queue_resume():
    worker.resume_queue()
    return jsonify({"ok": True, "queue_paused": False})


@bp.get("/jobs/events")
def jobs_events():
    """Global SSE channel: job lifecycle + pause/resume, for the Jobs
    page. Snapshot-on-subscribe mirrors the per-document ``events()``
    pattern, just keyed on the reserved ``GLOBAL_CHANNEL`` broker id
    instead of a document id."""

    def sse(event: str, data: dict) -> str:
        return f"event: {event}\ndata: {json.dumps(data)}\n\n"

    def generate():
        q = broker.subscribe(GLOBAL_CHANNEL)
        try:
            yield sse("snapshot", {
                "jobs": db.list_jobs(),
                "queue_paused": db.effective_queue_paused(),
            })
            while True:
                try:
                    kind, payload = q.get(timeout=config.HEARTBEAT_SECONDS)
                except queue.Empty:
                    yield ": ping\n\n"
                    continue
                yield sse(kind, payload)
        finally:
            broker.unsubscribe(GLOBAL_CHANNEL, q)

    return Response(
        generate(),
        mimetype="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )
