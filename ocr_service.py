"""OCR service layer: PDF rendering, thumbnails, Ollama/Tesseract engines.

Adapted from Local-OCR's ocr_service.py. Framework-free so the worker
thread can use it without touching Flask. All progress flows through an
``event_callback(kind, payload)``; pages render into a persistent per-
document storage directory (never a temp dir) so previews survive.
"""

from __future__ import annotations

import json
import queue
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable

import ollama
import pymupdf
from PIL import Image

import config
import db

EventCallback = Callable[[str, dict], None]


class OCRServiceError(Exception):
    """A service operation (Ollama, Tesseract, PDF rendering) failed."""


class OCRCancelled(OCRServiceError):
    """The job was cancelled by the user mid-flight."""


def check_cancel(cancelled) -> None:
    """Raise :class:`OCRCancelled` if the job has been stopped.

    Public because the summary pipeline shares the same contract.
    """
    if cancelled is not None and cancelled():
        raise OCRCancelled("Cancelled by user")


_check_cancel = check_cancel


def list_models(url: str = config.OLLAMA_URL) -> list[str]:
    """Fetch model tags from Ollama, deduplicated and sorted."""
    try:
        client = ollama.Client(host=url, timeout=config.MODEL_LIST_TIMEOUT)
        response = client.list()
        tags = {
            (getattr(item, "model", None) or "").strip()
            for item in response.models
        }
    except Exception as exc:
        raise OCRServiceError(f"Could not fetch models from {url}: {exc}") from exc
    tags.discard("")
    return sorted(tags, key=str.lower)


def unload_other_models(client: ollama.Client, keep: str,
                        emit: EventCallback | None = None) -> None:
    """Evict every resident model except ``keep``.

    Ollama keeps a model in RAM for five minutes after a request and, on a
    CPU-only host, is happy to hold three at once. On this 8 GB Pi that is
    an out-of-memory reboot waiting to happen the moment someone compares
    a 1.7B model with an 8B one. A zero keep_alive request unloads a model
    immediately, so we make room before loading the next one.
    """
    try:
        loaded = [(getattr(m, "model", None) or "") for m in client.ps().models]
    except Exception as exc:
        # Eviction is what keeps this Pi from an OOM reboot; a silent
        # failure here would remove the only warning before the crash.
        if emit is not None:
            emit("log", {"msg": f"Could not list resident models: {exc}"})
        return
    for name in loaded:
        if not name or name == keep:
            continue
        if emit is not None:
            emit("log", {"msg": f"Unloading {name} to free memory..."})
        try:
            client.generate(model=name, prompt="", keep_alive=0)
        except Exception as exc:
            if emit is not None:
                emit("log", {"msg": f"Could not unload {name}: {exc}"})


def unload_all(client: ollama.Client) -> list[str]:
    """Evict every currently resident model — the Settings page's manual
    "Unload now" button. Unlike ``unload_other_models`` there is nothing
    to keep loaded: this is an explicit user action, not a per-job safety
    net, so a failure to even list residents is raised rather than
    swallowed (the caller reports it to the page).

    Note (finding 16): ``ps()`` and the per-model ``generate(...,
    keep_alive=0)`` calls below are not one atomic operation — a job
    could in theory start and load a model into the exact window between
    the two, and this function would then have no way of knowing it
    needs unloading too. Acceptable and left as-is: this is a manual,
    human-triggered action on a single-worker box, not a safety net, and
    the window is a request or two wide at most.
    """
    try:
        loaded = [(getattr(m, "model", None) or "") for m in client.ps().models]
    except Exception as exc:
        raise OCRServiceError(f"Could not list resident models: {exc}") from exc
    unloaded = []
    for name in loaded:
        if not name:
            continue
        try:
            client.generate(model=name, prompt="", keep_alive=0)
            unloaded.append(name)
        except Exception:
            pass
    return unloaded


def tesseract_available() -> bool:
    try:
        # A non-zero exit means the binary is there but broken (a missing
        # shared library, say); treat that as unavailable rather than
        # failing later on the first page.
        result = subprocess.run(
            ["tesseract", "--version"], capture_output=True, timeout=10
        )
        return result.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def tesseract_list_langs() -> list[str]:
    """Installed Tesseract recognition languages (``tesseract
    --list-langs``) — backs the Settings page's language checkboxes.
    Its first line is a banner ("List of available languages..."), not a
    language code; ``[]`` on any failure rather than raising, so a
    missing/broken Tesseract just yields an empty checkbox list instead
    of breaking the Settings page.
    """
    try:
        result = subprocess.run(
            ["tesseract", "--list-langs"], capture_output=True,
            text=True, timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if result.returncode != 0:
        return []
    lines = [line.strip() for line in result.stdout.splitlines()]
    return sorted(line for line in lines[1:] if line)


def make_thumbnail(image_path: Path, thumb_path: Path,
                   max_side: int = config.THUMBNAIL_MAX_SIDE) -> None:
    with Image.open(image_path) as img:
        thumb = img.convert("RGB")
        thumb.thumbnail((max_side, max_side))
        thumb.save(thumb_path, format="PNG")


def prepare_image(src_path: Path, pages_dir: Path, thumbs_dir: Path,
                  emit: EventCallback) -> list[Path]:
    """Normalize a single uploaded image into the page-0001 slot."""
    page_path = pages_dir / "page_0001.png"
    try:
        with Image.open(src_path) as img:
            img.convert("RGB").save(page_path, format="PNG")
        make_thumbnail(page_path, thumbs_dir / "page_0001.png")
    except Exception as exc:
        raise OCRServiceError(f"Could not read image: {exc}") from exc
    emit("page_rendered", {"page": 1, "total": 1})
    return [page_path]


def _render_marker(pages_dir: Path) -> Path:
    return pages_dir / "render.json"


def cached_render(pages_dir: Path, thumbs_dir: Path, dpi: int) -> int | None:
    """Page count if ``pages_dir``/``thumbs_dir`` already hold a complete
    render at this dpi — lets a same-dpi run skip re-rendering PDF pages
    entirely.

    Returns ``None`` on a missing/corrupt marker, a dpi mismatch, or any
    expected page or thumbnail file no longer being present (a missing
    thumbnail would otherwise leave a permanently blank grid cell, since
    document.js only ever sets a thumbnail's ``img.src`` once, from the
    'page_rendered' event); the caller falls back to a normal render,
    which overwrites the marker via ``record_render``.
    """
    try:
        info = json.loads(_render_marker(pages_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if info.get("dpi") != dpi:
        return None
    count = info.get("page_count")
    if not isinstance(count, int) or count <= 0:
        return None
    for n in range(1, count + 1):
        name = f"page_{n:04d}.png"
        if not (pages_dir / name).exists() or not (thumbs_dir / name).exists():
            return None
    return count


def record_render(pages_dir: Path, dpi: int, page_count: int) -> None:
    """Mark ``pages_dir`` as holding a complete render at ``dpi`` — a run
    at a different dpi will not match and re-renders, overwriting this."""
    try:
        _render_marker(pages_dir).write_text(
            json.dumps({"dpi": dpi, "page_count": page_count}),
            encoding="utf-8",
        )
    except OSError:
        pass  # best-effort cache marker; a missing one just skips reuse


def render_pdf(pdf_path: Path, dpi: int, pages_dir: Path, thumbs_dir: Path,
               emit: EventCallback, cancelled=None) -> list[Path]:
    """Render every PDF page to PNG + thumbnail in the storage dirs."""
    try:
        document = pymupdf.open(pdf_path)
    except Exception as exc:
        raise OCRServiceError(f"Could not open PDF: {exc}") from exc
    # Invalidate the cache marker before touching page 1: a render
    # cancelled or failed partway at a *different* dpi would otherwise
    # leave the old marker valid while some page files on disk are
    # already the new dpi — the next same-old-dpi run would get a
    # mixed-dpi "hit". Missing marker is a normal, silent no-op.
    _render_marker(pages_dir).unlink(missing_ok=True)
    with document:
        if document.needs_pass:
            raise OCRServiceError(
                "PDF is password-protected; encrypted documents are not supported."
            )
        page_count = document.page_count
        if page_count == 0:
            raise OCRServiceError("PDF contains no pages.")
        emit("page_count", {"total": page_count})
        image_paths: list[Path] = []
        for index in range(page_count):
            _check_cancel(cancelled)
            page_no = index + 1
            emit("progress", {"phase": "render", "current": page_no,
                              "total": page_count})
            emit("log", {"msg": f"Rendering page {page_no}/{page_count}..."})
            try:
                page = document.load_page(index)
                pixmap = page.get_pixmap(
                    dpi=dpi, colorspace=pymupdf.csRGB, alpha=False
                )
                image_path = pages_dir / f"page_{page_no:04d}.png"
                pixmap.save(str(image_path))
                make_thumbnail(image_path, thumbs_dir / f"page_{page_no:04d}.png")
            except Exception as exc:
                raise OCRServiceError(
                    f"Failed to render page {page_no}/{page_count}: {exc}"
                ) from exc
            emit("page_rendered", {"page": page_no, "total": page_count})
            image_paths.append(image_path)
    record_render(pages_dir, dpi, page_count)
    return image_paths


def _messages_for(model: str, image_path: Path) -> list[dict]:
    if model.startswith("glm-ocr"):
        return [{
            "role": "user",
            "content": config.GLM_OCR_PROMPT,
            "images": [str(image_path)],
        }]
    return [
        {"role": "system", "content": config.SYSTEM_PROMPT},
        {"role": "user", "content": config.USER_PROMPT,
         "images": [str(image_path)]},
    ]


_capabilities_cache: dict[str, list[str]] = {}


def model_capabilities(client: ollama.Client, model: str) -> list[str]:
    """Ollama's capability tags for a model ("vision", "thinking", ...).

    Cached: ``show()`` is a round-trip per model and the answer only
    changes when a model is re-pulled. Only a *successful* lookup is
    cached (finding 12) — a transient ``show()`` failure (Ollama briefly
    unreachable, say) would otherwise wedge every caller behind an empty
    ``[]`` for the rest of the process; returning it uncached instead
    lets the very next call retry.
    """
    if model in _capabilities_cache:
        return _capabilities_cache[model]
    try:
        info = client.show(model)
        caps = list(getattr(info, "capabilities", None) or [])
    except Exception:
        return []
    _capabilities_cache[model] = caps
    return caps


def model_supports_thinking(client: ollama.Client, model: str) -> bool:
    return "thinking" in model_capabilities(client, model)


def invalidate_capabilities(model: str) -> None:
    """Drop one model's cached capabilities — call after a successful
    Settings pull or delete (Phase 5). The cache otherwise never expires,
    so a freshly (re-)pulled model would keep showing whatever
    capabilities (or lack of them) an earlier tag under the same name
    had.
    """
    _capabilities_cache.pop(model, None)


def invalidate_all_capabilities() -> None:
    """Drop every cached capability — call when the ``ollama_url``
    setting changes (finding 12): every cached entry may describe a
    model on the *old* host, which the new host might not even have, or
    might have under different capabilities.
    """
    _capabilities_cache.clear()


def list_models_detailed(url: str) -> list[dict]:
    """Installed models with on-disk size, capabilities, and residency —
    backs the Settings page's Models section. A single ``ps()`` call
    answers "which of these is resident" for every row at once, cheaper
    than asking per model.
    """
    try:
        client = ollama.Client(host=url, timeout=config.MODEL_LIST_TIMEOUT)
        listing = client.list().models
    except Exception as exc:
        raise OCRServiceError(f"Could not fetch models from {url}: {exc}") from exc
    resident: dict[str, str | None] = {}
    try:
        for m in client.ps().models:
            name = getattr(m, "model", None)
            if name:
                expires = getattr(m, "expires_at", None)
                # ISO 8601, not str(datetime)'s space-separated repr —
                # settings.js needs something `new Date()` can parse
                # reliably to compute a "unloads in ~N min" label
                # (finding 15).
                resident[name] = expires.isoformat() if expires else None
    except Exception:
        resident = {}
    models = []
    for item in listing:
        name = (getattr(item, "model", None) or "").strip()
        if not name:
            continue
        caps = model_capabilities(client, name)
        size = getattr(item, "size", None) or 0
        models.append({
            "id": name,
            "size_bytes": int(size),
            "vision": "vision" in caps,
            "thinking": "thinking" in caps,
            "resident": name in resident,
            "expires_at": resident.get(name),
        })
    models.sort(key=lambda m: m["id"].lower())
    return models


def _stats_from(chunk) -> dict:
    """Extract Ollama's final-chunk metrics — mirrors
    ``summarizer._stats_from`` field-for-field so OCR and summary runs
    report the same numbers the same way."""
    def ms(value):
        return round(value / 1_000_000) if value else None

    return {
        "prompt_tokens": getattr(chunk, "prompt_eval_count", None),
        "eval_tokens": getattr(chunk, "eval_count", None),
        "total_ms": ms(getattr(chunk, "total_duration", None)),
        "load_ms": ms(getattr(chunk, "load_duration", None)),
        "prompt_ms": ms(getattr(chunk, "prompt_eval_duration", None)),
        "eval_ms": ms(getattr(chunk, "eval_duration", None)),
    }


def _ocr_page_ollama(client: ollama.Client, model: str, image_path: Path,
                     page_no: int, emit: EventCallback,
                     cancelled=None) -> tuple[str, dict]:
    chunks: list[str] = []
    stats: dict = {}
    stream = client.chat(
        model=model,
        messages=_messages_for(model, image_path),
        stream=True,
        options={"num_predict": config.OCR_NUM_PREDICT, "temperature": 0,
                 "num_ctx": config.OCR_NUM_CTX},
    )
    for chunk in stream:
        _check_cancel(cancelled)
        message = getattr(chunk, "message", None)
        # Reasoning models stream hidden "thinking" separately from the
        # answer; surface it live but keep it out of the final page text.
        think = getattr(message, "thinking", None) or ""
        if think:
            emit("thinking_chunk", {"page": page_no, "text": think})
        delta = getattr(message, "content", None) or ""
        if delta:
            chunks.append(delta)
            emit("stream_chunk", {"page": page_no, "text": delta})
        if getattr(chunk, "done", False):
            stats = _stats_from(chunk)
    return "".join(chunks).strip(), stats


def call_interruptible(func: Callable[[], object], cancelled,
                       name: str = "ollama-call"):
    """Run one Ollama request without blocking the worker on it.

    The request runs in a helper thread; the worker polls for the result
    and checks cancellation twice a second. A blocked socket read cannot
    be interrupted from outside (closing the fd does not wake a thread
    already in recv), so on Stop we abandon the request instead — Ollama
    notices the closed connection and aborts once it starts generating.
    """
    result_q: queue.Queue = queue.Queue(maxsize=1)

    def run():
        try:
            result_q.put(("ok", func()))
        except BaseException as exc:
            result_q.put(("err", exc))

    thread = threading.Thread(target=run, name=name, daemon=True)
    thread.start()
    while True:
        try:
            kind, value = result_q.get(timeout=0.5)
            break
        except queue.Empty:
            try:
                _check_cancel(cancelled)
            except OCRCancelled:
                with _abandoned_lock:
                    _abandoned.append(thread)
                raise
    if kind == "err":
        raise value
    return value


_abandoned: list[threading.Thread] = []
_abandoned_lock = threading.Lock()


def wait_for_abandoned(timeout: float = 90.0,
                       emit: EventCallback | None = None) -> None:
    """Block until requests abandoned by a Stop have actually finished.

    The model stays loaded — and keeps generating — until Ollama notices
    the dead connection. Starting the next job before then would load a
    second model on top of it, which this Pi does not have the RAM for.
    """
    with _abandoned_lock:
        threads = [t for t in _abandoned if t.is_alive()]
        _abandoned[:] = []
    if not threads:
        return
    if emit is not None:
        emit("log", {"msg": "Waiting for the stopped request to release "
                            "the model..."})
    deadline = time.monotonic() + timeout
    for thread in threads:
        thread.join(max(0.0, deadline - time.monotonic()))


def _ocr_page_interruptible(client, model, image_path, page_no, emit,
                            cancelled) -> tuple[str, dict]:
    return call_interruptible(
        lambda: _ocr_page_ollama(
            client, model, image_path, page_no, emit, cancelled),
        cancelled, name=f"ocr-page-{page_no}",
    )


def _ocr_page_tesseract(image_path: Path, langs: str) -> str:
    result = subprocess.run(
        ["tesseract", str(image_path), "-", "-l", langs],
        capture_output=True, text=True, timeout=120,
    )
    if result.returncode != 0:
        raise OCRServiceError(
            f"Tesseract failed: {result.stderr.strip() or 'unknown error'}"
        )
    return result.stdout.strip()


def recognize_images(model: str, image_paths: list[Path],
                     emit: EventCallback,
                     page_done: Callable[[int, str, str, dict, int | None], None],
                     cancelled=None, register_client=None,
                     langs: str | None = None) -> list[str]:
    """OCR each page image in order; empty pages are recorded, not fatal.

    ``page_done(page_no, status, text, stats, ms)`` persists each page as
    it finishes so a crash mid-document loses at most the in-flight page.
    ``stats`` is Ollama's final-chunk metrics (``{}`` for Tesseract, or
    for an Ollama page whose stream never delivered a ``done=True``
    chunk at all — some model runners omit it on a natural stop rather
    than a ``num_predict``-forced "length" stop, e.g. glm-ocr:q8_0 on
    Ollama 0.32.11; qwen3 et al. do send it). ``ms`` is Tesseract's own
    wall-clock duration for that page, or Ollama's self-reported
    ``total_ms`` when present — the model's own accounting is trusted
    over wall clock once it is available, since it excludes this
    process's queueing/interruptible-thread overhead — falling back to
    this process's own wall clock when the server reported no stats at
    all, so ``ms`` is never ``None`` just because the model stayed
    silent about it (tokens still are, in that case).
    """
    total = len(image_paths)
    use_tesseract = model == config.TESSERACT_MODEL_ID
    client = None
    if not use_tesseract:
        try:
            client = ollama.Client(
                host=db.effective_ollama_url(),
                timeout=config.OCR_STREAM_IDLE_TIMEOUT,
            )
        except Exception as exc:
            raise OCRServiceError(
                f"Could not create Ollama client: {exc}"
            ) from exc
        if register_client is not None:
            # Lets the worker force-close the connection on Stop, which
            # interrupts a request blocked in the model's silent prefill.
            register_client(client)
        unload_other_models(client, model, emit)
        if model_supports_thinking(client, model):
            emit("log", {"msg": f"{model} is a reasoning model — its "
                                "thinking is shown dimmed in the live view."})

    results: list[str] = []
    for page_no, image_path in enumerate(image_paths, start=1):
        _check_cancel(cancelled)
        emit("progress", {"phase": "ocr", "current": page_no, "total": total})
        engine = "Tesseract" if use_tesseract else f"Ollama ({model})"
        emit("log", {"msg": f"Recognizing page {page_no}/{total} with {engine}..."})
        stats: dict = {}
        ms: int | None = None
        try:
            if use_tesseract:
                t0 = time.monotonic()
                text = _ocr_page_tesseract(image_path, langs or config.TESSERACT_LANGS)
                ms = round((time.monotonic() - t0) * 1000)
            else:
                t0 = time.monotonic()
                text, stats = _ocr_page_interruptible(
                    client, model, image_path, page_no, emit, cancelled)
                # Ollama's own total_ms is trusted over wall clock when
                # present, but not every model runner sends a final
                # metrics chunk on a natural stop (observed 2026-08-22:
                # glm-ocr:q8_0 on Ollama 0.32.11 streams 307 chunks, all
                # done=False, when num_predict never forces a "length"
                # stop) — fall back to wall clock so ms is never None
                # just because the server stayed silent about it. Tokens
                # stay NULL in that case; the UI only renders non-null
                # per-page stats fields (F3).
                ms = stats.get("total_ms") or round((time.monotonic() - t0) * 1000)
        except OCRServiceError:
            raise
        except Exception as exc:
            # A force-closed connection surfaces as a transport error;
            # report it as a cancellation, not a failure.
            _check_cancel(cancelled)
            raise OCRServiceError(
                f"OCR failed on page {page_no}/{total} (model {model!r}): {exc}"
            ) from exc
        status = "done" if text else "empty"
        if not text:
            emit("log", {"msg": f"Page {page_no}/{total} returned no text "
                                "(blank page?), continuing."})
        page_done(page_no, status, text, stats, ms)
        # F3: carry the same per-page stats persisted by page_done() on
        # the live event too, so the Text tab shows them immediately
        # instead of only after a reload re-fetches from run_pages.
        emit("page_done", {"page": page_no, "total": total,
                           "status": status, "text": text,
                           "prompt_tokens": (stats or {}).get("prompt_tokens"),
                           "eval_tokens": (stats or {}).get("eval_tokens"),
                           "ms": ms})
        results.append(text)
    return results


def save_markdown_atomic(output_path: Path, content: str) -> None:
    """Write UTF-8 markdown via a temp file + atomic replace."""
    import os
    import tempfile
    normalized = content.replace("\r\n", "\n").replace("\r", "\n")
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", newline="\n", delete=False,
            dir=output_path.parent, prefix=f".{output_path.stem}_",
            suffix=".tmp",
        ) as tmp_file:
            tmp_path = Path(tmp_file.name)
            tmp_file.write(normalized)
            tmp_file.flush()
            # This Pi does get unclean reboots under memory pressure. Without
            # the fsyncs, result.md can survive one as an empty file while
            # the database still says the document is done.
            os.fsync(tmp_file.fileno())
        os.replace(tmp_path, output_path)
        dir_fd = os.open(output_path.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except Exception as exc:
        if tmp_path is not None:
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise OCRServiceError(f"Could not save output file: {exc}") from exc
