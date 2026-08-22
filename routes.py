"""HTTP surface: pages, uploads, images, results, and the SSE stream."""

from __future__ import annotations

import json
import queue
import re
import shutil
from datetime import datetime
from urllib.parse import urlparse

import ollama
from flask import (
    Blueprint, Response, abort, jsonify, redirect, render_template,
    request, send_file, url_for,
)
from werkzeug.utils import secure_filename

import config
import db
import doc_stats
import ocr_service
import summarizer
import system_info
import worker
from events import GLOBAL_CHANNEL, broker

bp = Blueprint("main", __name__)


@bp.get("/")
def index():
    return render_template(
        "index.html",
        documents=db.list_documents(),
        dpi_options=config.DPI_OPTIONS,
        default_dpi=db.effective_default_dpi(),
    )


@bp.get("/api/models")
def api_models():
    """OCR engines by default; ``?kind=text`` lists summary-capable models."""
    url = db.effective_ollama_url()
    if request.args.get("kind") == "text":
        try:
            models = summarizer.list_text_models(url)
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
        models = ocr_service.list_models(url)
    except ocr_service.OCRServiceError:
        models = []
    entries = []
    if ocr_service.tesseract_available():
        entries.append({
            "id": config.TESSERACT_MODEL_ID,
            "label": "Tesseract — fast (no tables)",
        })
    entries.extend({"id": m, "label": m} for m in models)
    default_model = db.effective_default_model()
    for entry in entries:
        entry["default"] = entry["id"] == default_model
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


def _fmt_s_per_page(value: float | None) -> str | None:
    return f"{value:.2f} s/page" if value is not None else None


def _document_stats(doc, runs) -> dict:
    """Details-tab statistics: on-disk footprint plus render/OCR
    seconds-per-page from the active run, if any. Byte counts stay raw
    (tested directly); human-readable strings are precomputed here too so
    the template needs no custom Jinja filters."""
    footprint = doc_stats.storage_footprint(worker.doc_dir(doc["id"]))
    active_run = next(
        (r for r in runs if r["id"] == doc["active_run_id"]), None)
    render_s_per_page = doc_stats.seconds_per_page(
        active_run["render_ms"] if active_run else None, doc["page_count"])
    ocr_s_per_page = doc_stats.seconds_per_page(
        active_run["ocr_ms"] if active_run else None, doc["page_count"])
    return {
        **footprint,
        "runs_count": len(runs),
        "render_s_per_page": render_s_per_page,
        "ocr_s_per_page": ocr_s_per_page,
        "original_human": doc_stats.format_bytes(footprint["original_bytes"]),
        "pages_human": doc_stats.format_bytes(footprint["pages_bytes"]),
        "thumbs_human": doc_stats.format_bytes(footprint["thumbs_bytes"]),
        "render_ms": active_run["render_ms"] if active_run else None,
        "ocr_ms": active_run["ocr_ms"] if active_run else None,
        "render_s_per_page_human": _fmt_s_per_page(render_s_per_page),
        "ocr_s_per_page_human": _fmt_s_per_page(ocr_s_per_page),
    }


@bp.get("/doc/<int:doc_id>")
def document(doc_id):
    doc = _get_doc_or_404(doc_id)
    ahead = db.queue_ahead(doc_id) if doc["status"] == "queued" else 0
    runs = db.list_ocr_runs(doc_id)
    summary_rows = db.list_summaries(doc_id)
    stats = _document_stats(doc, runs)
    stats["summaries_count"] = len(summary_rows)
    return render_template(
        "document.html", doc=doc, pages=db.get_pages(doc_id),
        queue_ahead=ahead, queue_paused=db.effective_queue_paused(),
        has_active_summary=db.has_active_summary(doc_id),
        ocr_elapsed=_elapsed(doc["started_at"], doc["finished_at"]),
        presets=config.SUMMARY_PRESETS,
        default_preset=config.DEFAULT_SUMMARY_PRESET,
        profile_pages=config.SUMMARY_PROFILE_PAGES,
        dpi_options=config.DPI_OPTIONS,
        output_languages=config.SUMMARY_OUTPUT_LANGUAGES,
        default_output_language=db.effective_default_output_language(),
        runs=runs, summaries=summary_rows, stats=stats,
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
                    "active_run_id": doc["active_run_id"],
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
                    "text": page["text"] or "",
                    "prompt_tokens": page["prompt_tokens"],
                    "eval_tokens": page["eval_tokens"], "ms": page["ms"]})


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
    doc = _get_doc_or_404(doc_id)
    payload = request.get_json(silent=True) or request.form
    model = (payload.get("model") or "").strip()
    preset = (payload.get("preset") or config.DEFAULT_SUMMARY_PRESET).strip()
    instruction = (payload.get("instruction") or "").strip()
    output_language = (payload.get("output_language") or "").strip() or None

    if not model:
        return jsonify({"error": "Pick a model first."}), 400
    if preset not in config.SUMMARY_PRESETS:
        return jsonify({"error": f"Unknown summary style {preset!r}."}), 400
    if output_language and output_language not in config.SUMMARY_OUTPUT_LANGUAGES:
        return jsonify({
            "error": f"Unknown output language {output_language!r}."
        }), 400
    if preset == config.TRANSLATE_PRESET and not output_language:
        return jsonify({
            "error": "Translate needs a target language — pick one other "
                     "than \"Same as document\"."
        }), 400
    _, pages, _ = db.profile_source(doc_id)
    if not pages:
        return jsonify({
            "error": "This document has no extracted text yet — "
                     "run OCR first."
        }), 409

    summary_id = db.create_summary(
        doc_id, model, preset, instruction,
        output_language=output_language, source_run_id=doc["active_run_id"])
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


@bp.get("/doc/<int:doc_id>/runs")
def list_runs(doc_id):
    """JSON list of every OCR run for this document, newest first — the
    AI tab's run list re-fetches this after any run's status/metrics
    change (SSE events only carry a handful of fields, not the full
    row). Mirrors the existing ``GET /doc/<id>/summaries``. Carries
    ``active_run_id`` too, so the client can re-sync its own notion of
    which run is active (e.g. after deleting the active run promotes a
    different one) without a full page reload."""
    doc = _get_doc_or_404(doc_id)
    return jsonify({
        "runs": [dict(r) for r in db.list_ocr_runs(doc_id)],
        "active_run_id": doc["active_run_id"],
    })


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


@bp.get("/doc/<int:doc_id>/run/<int:run_id>/pages")
def run_pages(doc_id, run_id):
    """One run's per-page text/metrics, regardless of whether it is the
    document's active run — feeds the Text-tab run selector and the
    AI-tab compare view."""
    row = db.get_ocr_run(run_id)
    if row is None or row["doc_id"] != doc_id:
        abort(404)
    return jsonify({
        "run": dict(row),
        "pages": [
            {"page_no": p["page_no"], "status": p["status"],
             "text": p["text"] or "", "prompt_tokens": p["prompt_tokens"],
             "eval_tokens": p["eval_tokens"], "ms": p["ms"]}
            for p in db.get_run_pages(run_id)
        ],
    })


@bp.post("/doc/<int:doc_id>/run/<int:run_id>/activate")
def activate_run(doc_id, run_id):
    """Make a non-active but finished run the one shown live: moves
    ``active_run_id``, mirrors ``documents.status``/``model``/``dpi``, and
    rewrites ``result.md`` from this run's pages so future summaries
    source from it too.

    Refuses outright while the document has anything in flight (finding
    1): activating an older run mid-job would otherwise flip
    ``documents.status`` back to 'done' while the worker is still writing
    the in-flight run's pages, and the worker's own finish would then
    rewrite ``result.md`` from that run while ``active_run_id`` points
    elsewhere. The status check here is only the fast path — the same
    predicate is re-checked atomically inside ``db.set_active_run``.
    """
    doc = _get_doc_or_404(doc_id)
    row = db.get_ocr_run(run_id)
    if row is None or row["doc_id"] != doc_id:
        abort(404)
    # 404s (not this document's run) must win over 409 (this document is
    # mid-job) — checked in that order.
    if doc["status"] not in ("done", "error"):
        return _conflict(doc_id, _STILL_PROCESSING)
    if row["status"] != "done":
        return _conflict(doc_id, "Only a finished run can be made active.")
    if not db.set_active_run(doc_id, run_id):
        return _conflict(doc_id, _STILL_PROCESSING)
    texts = db.get_run_page_texts(run_id)
    ocr_service.save_markdown_atomic(
        worker.doc_dir(doc_id) / "result.md", "\n\n".join(texts))
    if _wants_json():
        return jsonify({"ok": True, "run": dict(db.get_ocr_run(run_id))})
    return redirect(url_for("main.document", doc_id=doc_id), code=303)


def _parse_rating(payload) -> tuple[int | None, str | None]:
    """(rating, error) — ``None`` clears the rating; anything else must
    be an integer 1-5."""
    raw = payload.get("rating")
    if raw in (None, ""):
        return None, None
    try:
        rating = int(raw)
    except (TypeError, ValueError):
        return None, "Rating must be a number from 1 to 5."
    if not (1 <= rating <= 5):
        return None, "Rating must be a number from 1 to 5."
    return rating, None


@bp.post("/doc/<int:doc_id>/run/<int:run_id>/rating")
def set_run_rating_route(doc_id, run_id):
    row = db.get_ocr_run(run_id)
    if row is None or row["doc_id"] != doc_id:
        abort(404)
    payload = request.get_json(silent=True) or request.form
    rating, error = _parse_rating(payload)
    if error:
        return jsonify({"error": error}), 400
    db.set_run_rating(run_id, rating)
    return jsonify({"ok": True, "rating": rating})


_NOTES_MAX_LEN = 500


def _parse_notes(payload) -> tuple[str | None, str | None]:
    """(notes, error) — the "notes" key must be present at all (a
    missing key is a client bug, not "clear the notes"; ``null``/``""``
    both explicitly clear); truncated server-side to
    ``_NOTES_MAX_LEN`` regardless of the client's own maxlength."""
    if "notes" not in payload:
        return None, "Missing 'notes' field."
    notes = (payload.get("notes") or "").strip()[:_NOTES_MAX_LEN] or None
    return notes, None


@bp.post("/doc/<int:doc_id>/run/<int:run_id>/notes")
def set_run_notes_route(doc_id, run_id):
    row = db.get_ocr_run(run_id)
    if row is None or row["doc_id"] != doc_id:
        abort(404)
    payload = request.get_json(silent=True) or request.form
    notes, error = _parse_notes(payload)
    if error:
        return jsonify({"error": error}), 400
    db.set_run_notes(run_id, notes)
    return jsonify({"ok": True, "notes": notes})


@bp.post("/doc/<int:doc_id>/summary/<int:summary_id>/rating")
def set_summary_rating_route(doc_id, summary_id):
    _get_summary_or_404(doc_id, summary_id)
    payload = request.get_json(silent=True) or request.form
    rating, error = _parse_rating(payload)
    if error:
        return jsonify({"error": error}), 400
    db.set_summary_rating(summary_id, rating)
    return jsonify({"ok": True, "rating": rating})


@bp.post("/doc/<int:doc_id>/summary/<int:summary_id>/notes")
def set_summary_notes_route(doc_id, summary_id):
    _get_summary_or_404(doc_id, summary_id)
    payload = request.get_json(silent=True) or request.form
    notes, error = _parse_notes(payload)
    if error:
        return jsonify({"error": error}), 400
    db.set_summary_notes(summary_id, notes)
    return jsonify({"ok": True, "notes": notes})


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
        "pulls": worker.list_pulls(),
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
                "pulls": worker.list_pulls(),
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


# --------------------------------------------------------------- settings

# Ollama model names (e.g. "qwen3:0.6b", "myuser/mymodel:tag") — used to
# validate both a pull request and a delete route's path segment before
# either ever reaches the ollama client, since neither is a shell
# command but a typo'd/hostile value should still never reach Ollama's
# own API unexamined.
_MODEL_NAME_RE = re.compile(r"^[A-Za-z0-9._:/-]+$")


def _valid_model_name(name: str) -> bool:
    return bool(name) and not name.startswith("-") and bool(_MODEL_NAME_RE.match(name))


# The only keys POST /api/settings will ever write — anything else is a
# 400, not a silently-ignored typo.
_SETTINGS_KEYS = {
    "ollama_url", "default_dpi", "default_model", "tesseract_langs",
    "default_output_language",
}


def _effective_settings_dict() -> dict:
    return {
        "ollama_url": db.effective_ollama_url(),
        "default_dpi": db.effective_default_dpi(),
        "default_model": db.effective_default_model(),
        "tesseract_langs": db.effective_tesseract_langs(),
        "default_output_language": db.effective_default_output_language(),
    }


@bp.get("/settings")
def settings_page():
    selected_langs = set(
        (db.effective_tesseract_langs() or "").split("+")) - {""}
    return render_template(
        "settings.html",
        ollama_url=db.effective_ollama_url(),
        dpi_options=config.DPI_OPTIONS,
        default_dpi=db.effective_default_dpi(),
        default_model=db.effective_default_model(),
        available_langs=ocr_service.tesseract_list_langs(),
        selected_langs=selected_langs,
        default_output_language=db.effective_default_output_language(),
        output_languages=config.SUMMARY_OUTPUT_LANGUAGES,
    )


@bp.post("/api/settings")
def api_settings():
    """Accepts a partial dict of known setting keys; validates each key
    present, writes only the ones that pass, and applies to new jobs
    without a restart — every job/request re-reads the ``effective_*()``
    accessors itself rather than caching config at boot."""
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "Expected a JSON object body."}), 400
    unknown = set(payload) - _SETTINGS_KEYS
    if unknown:
        return jsonify({
            "error": f"Unknown setting(s): {', '.join(sorted(unknown))}"
        }), 400

    updates: dict[str, str | None] = {}

    if "default_dpi" in payload:
        try:
            dpi = int(payload["default_dpi"])
        except (TypeError, ValueError):
            return jsonify({"error": "default_dpi must be a number."}), 400
        if dpi not in config.DPI_OPTIONS:
            return jsonify({
                "error": f"default_dpi must be one of {config.DPI_OPTIONS}."
            }), 400
        updates["default_dpi"] = str(dpi)

    if "ollama_url" in payload:
        url = (payload["ollama_url"] or "").strip()
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            return jsonify({
                "error": "ollama_url must be a valid http(s) URL."
            }), 400
        updates["ollama_url"] = url.rstrip("/")

    if "default_model" in payload:
        model = (payload["default_model"] or "").strip()
        if not _valid_model_name(model):
            return jsonify({
                "error": "default_model is not a valid model name."
            }), 400
        updates["default_model"] = model

    if "tesseract_langs" in payload:
        raw = payload["tesseract_langs"]
        if isinstance(raw, list):
            codes = [str(c).strip() for c in raw if str(c).strip()]
        else:
            codes = [c.strip() for c in str(raw or "").split("+") if c.strip()]
        if not codes:
            return jsonify({
                "error": "Pick at least one Tesseract language."
            }), 400
        available = set(ocr_service.tesseract_list_langs())
        # An empty ``available`` means tesseract --list-langs itself
        # failed (missing binary, e.g. in a dev/test environment) — skip
        # the subset check rather than reject every value on a box that
        # cannot answer the question either way.
        invalid = [c for c in codes if available and c not in available]
        if invalid:
            return jsonify({
                "error": f"Unknown Tesseract language(s): {', '.join(invalid)}"
            }), 400
        updates["tesseract_langs"] = "+".join(codes)

    if "default_output_language" in payload:
        lang = (payload["default_output_language"] or "").strip()
        if lang and lang not in config.SUMMARY_OUTPUT_LANGUAGES:
            return jsonify({
                "error": f"Unknown output language {lang!r}."
            }), 400
        updates["default_output_language"] = lang or None

    for key, value in updates.items():
        db.set_setting(key, value)

    if "ollama_url" in updates:
        # Every cached capability may describe a model on the *old*
        # host — the new one might not even have it, or might answer
        # differently (finding 12).
        ocr_service.invalidate_all_capabilities()

    return jsonify({"ok": True, "settings": _effective_settings_dict()})


@bp.get("/api/settings/models")
def api_settings_models():
    try:
        models = ocr_service.list_models_detailed(db.effective_ollama_url())
    except ocr_service.OCRServiceError as exc:
        return jsonify({"error": str(exc), "models": []}), 502
    return jsonify({"models": models})


@bp.post("/api/settings/models/pull")
def api_pull_model():
    payload = request.get_json(silent=True) or request.form
    model = (payload.get("model") or "").strip()
    if not _valid_model_name(model):
        return jsonify({
            "error": "Enter a valid model name (e.g. qwen3:0.6b)."
        }), 400
    try:
        worker.enqueue_pull(model)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 409
    return jsonify({"ok": True, "model": model}), 202


@bp.post("/api/settings/models/<path:model>/pull/stop")
def api_stop_pull(model):
    """404s an unrecognized model name or one with no queued/running
    pull (finding 8) — without this, an arbitrary string would still
    return 200 while permanently growing ``worker._cancelled`` for a job
    that never existed."""
    if not _valid_model_name(model):
        abort(404)
    pull = worker.pull_status(model)
    if pull is None or pull["status"] not in ("queued", "running"):
        abort(404)
    worker.request_cancel_pull(model)
    return jsonify({"ok": True})


@bp.post("/api/settings/models/<path:model>/delete")
def api_delete_model(model):
    """Refuses while ``model`` is referenced by a queued/running OCR run
    or summary, is itself mid-pull, or is the current default OCR model
    (finding 7) — deleting out from under an in-flight job, or out from
    under the upload form's own default, would otherwise fail confusingly
    instead of with a clear reason up front."""
    if not _valid_model_name(model):
        abort(404)
    if model == db.effective_default_model():
        return jsonify({
            "error": f"{model} is the default OCR model — change the "
                     "default in Pages first."
        }), 409
    if db.model_in_use(model):
        return jsonify({
            "error": f"{model} is used by a queued or running job."
        }), 409
    pull = worker.pull_status(model)
    if pull is not None and pull["status"] in ("queued", "running"):
        return jsonify({"error": f"{model} is currently being pulled."}), 409
    try:
        client = ollama.Client(host=db.effective_ollama_url(),
                               timeout=config.MODEL_LIST_TIMEOUT)
        client.delete(model)
    except Exception as exc:
        return jsonify({"error": f"Could not delete {model}: {exc}"}), 502
    ocr_service.invalidate_capabilities(model)
    return jsonify({"ok": True})


@bp.post("/api/settings/models/unload")
def api_unload_models():
    """'Unload now' — evicts every currently resident model via the same
    zero-``keep_alive`` trick the OCR/summary paths use before loading a
    model, just triggered manually instead of automatically before a
    job."""
    try:
        client = ollama.Client(host=db.effective_ollama_url(),
                               timeout=config.MODEL_LIST_TIMEOUT)
        unloaded = ocr_service.unload_all(client)
    except ocr_service.OCRServiceError as exc:
        return jsonify({"error": str(exc)}), 502
    return jsonify({"ok": True, "unloaded": unloaded})


@bp.post("/api/settings/ollama/test")
def api_test_ollama():
    """Probes the given (or, if omitted, the currently effective) Ollama
    host and reports its version — the Settings page's 'test connection'
    button."""
    payload = request.get_json(silent=True) or request.form
    url = (payload.get("url") or "").strip() or db.effective_ollama_url()
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return jsonify({"ok": False, "error": "Not a valid http(s) URL."}), 400
    try:
        client = ollama.Client(host=url, timeout=5)
        resp = client._client.get("/api/version")
        if resp.status_code != 200:
            return jsonify({"ok": False, "error": f"HTTP {resp.status_code}"}), 502
        version = resp.json().get("version")
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 502
    return jsonify({"ok": True, "version": version})


# ------------------------------------------------------------------ about


@bp.get("/about")
def about_page():
    return render_template("about.html")


@bp.get("/api/system")
def api_system():
    return jsonify(system_info.snapshot(db.effective_ollama_url()))
