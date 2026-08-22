"""OCR service layer: PDF rendering, thumbnails, Ollama/Tesseract engines.

Adapted from Local-OCR's ocr_service.py. Framework-free so the worker
thread can use it without touching Flask. All progress flows through an
``event_callback(kind, payload)``; pages render into a persistent per-
document storage directory (never a temp dir) so previews survive.
"""

from __future__ import annotations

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


def render_pdf(pdf_path: Path, dpi: int, pages_dir: Path, thumbs_dir: Path,
               emit: EventCallback, cancelled=None) -> list[Path]:
    """Render every PDF page to PNG + thumbnail in the storage dirs."""
    try:
        document = pymupdf.open(pdf_path)
    except Exception as exc:
        raise OCRServiceError(f"Could not open PDF: {exc}") from exc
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
    changes when a model is re-pulled.
    """
    if model not in _capabilities_cache:
        try:
            info = client.show(model)
            caps = list(getattr(info, "capabilities", None) or [])
        except Exception:
            caps = []
        _capabilities_cache[model] = caps
    return _capabilities_cache[model]


def model_supports_thinking(client: ollama.Client, model: str) -> bool:
    return "thinking" in model_capabilities(client, model)


def _ocr_page_ollama(client: ollama.Client, model: str, image_path: Path,
                     page_no: int, emit: EventCallback,
                     cancelled=None) -> str:
    chunks: list[str] = []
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
    return "".join(chunks).strip()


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
                            cancelled) -> str:
    return call_interruptible(
        lambda: _ocr_page_ollama(
            client, model, image_path, page_no, emit, cancelled),
        cancelled, name=f"ocr-page-{page_no}",
    )


def _ocr_page_tesseract(image_path: Path) -> str:
    result = subprocess.run(
        ["tesseract", str(image_path), "-", "-l", config.TESSERACT_LANGS],
        capture_output=True, text=True, timeout=120,
    )
    if result.returncode != 0:
        raise OCRServiceError(
            f"Tesseract failed: {result.stderr.strip() or 'unknown error'}"
        )
    return result.stdout.strip()


def recognize_images(model: str, image_paths: list[Path],
                     emit: EventCallback,
                     page_done: Callable[[int, str, str], None],
                     cancelled=None, register_client=None) -> list[str]:
    """OCR each page image in order; empty pages are recorded, not fatal.

    ``page_done(page_no, status, text)`` persists each page as it finishes
    so a crash mid-document loses at most the in-flight page.
    """
    total = len(image_paths)
    use_tesseract = model == config.TESSERACT_MODEL_ID
    client = None
    if not use_tesseract:
        try:
            client = ollama.Client(
                host=config.OLLAMA_URL,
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
        try:
            if use_tesseract:
                text = _ocr_page_tesseract(image_path)
            else:
                text = _ocr_page_interruptible(
                    client, model, image_path, page_no, emit, cancelled)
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
        page_done(page_no, status, text)
        emit("page_done", {"page": page_no, "total": total,
                           "status": status, "text": text})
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
