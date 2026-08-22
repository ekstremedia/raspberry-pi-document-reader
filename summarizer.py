"""Summaries: ask a local text model to profile an extracted document.

Only the first pages that carry text are sent — enough for a document
profile, small enough to prefill quickly on a Pi CPU. Streaming and
cancellation reuse the machinery in :mod:`ocr_service`, so a summary can
be stopped as fast as an OCR job.
"""

from __future__ import annotations

from typing import Callable

import ollama

import config
import db
import ocr_service
from ocr_service import OCRServiceError

EventCallback = Callable[[str, dict], None]


def list_text_models(url: str = config.OLLAMA_URL) -> list[dict]:
    """Ollama models that can answer questions (vision-only OCR excluded).

    Each entry carries the on-disk size: on this Pi it is the single best
    predictor of how long a summary will take, so the UI shows it.
    """
    try:
        client = ollama.Client(host=url, timeout=config.MODEL_LIST_TIMEOUT)
        listing = client.list().models
    except Exception as exc:
        raise OCRServiceError(
            f"Could not fetch models from {url}: {exc}") from exc
    usable = []
    for item in listing:
        model = (getattr(item, "model", None) or "").strip()
        if not model or model.startswith(config.SUMMARY_EXCLUDE_MODELS):
            continue
        caps = ocr_service.model_capabilities(client, model)
        # No capability list means an older Ollama; assume it can chat.
        if caps and "completion" not in caps:
            continue
        size = getattr(item, "size", None) or 0
        usable.append({
            "id": model,
            "size_gb": round(size / 1e9, 1) if size else None,
            "thinking": "thinking" in caps,
        })
    usable.sort(key=lambda m: (m["size_gb"] or 0))
    return usable


def format_pages(pages: list[int]) -> str:
    """"1-3" for a contiguous run, else "1, 4, 7"."""
    if not pages:
        return ""
    if len(pages) > 1 and pages[-1] - pages[0] == len(pages) - 1:
        return f"{pages[0]}-{pages[-1]}"
    return ", ".join(str(p) for p in pages)


def summary_payload(row) -> dict:
    """One summary row as JSON for the API and the SSE stream."""
    if row is None:
        return {}
    data = {key: row[key] for key in row.keys()}
    data["preset_label"] = (
        config.SUMMARY_PRESETS.get(row["preset"], {}).get("label")
        or row["preset"]
    )
    return data


def preset_prompt(preset: str) -> str:
    entry = config.SUMMARY_PRESETS.get(preset)
    if entry is None:
        raise OCRServiceError(f"Unknown summary style {preset!r}.")
    return entry["prompt"]


def build_messages(preset: str, instruction: str | None, doc_name: str,
                   pages: list[int], source_text: str,
                   output_language: str | None = None) -> list[dict]:
    task = preset_prompt(preset)
    if instruction:
        task += f"\n\nAlso answer this specifically: {instruction.strip()}"
    page_list = ", ".join(str(p) for p in pages)
    system_prompt = config.SUMMARY_SYSTEM_PROMPT
    # Nothing in the app passes the literal string "same" today —
    # routes.summarize validates against config.SUMMARY_OUTPUT_LANGUAGES
    # and maps empty to None — but treat it as a synonym for None so this
    # function stays safe called standalone.
    if output_language and output_language.strip().lower() == "same":
        output_language = None
    if output_language:
        # Replace the same-language clause with a target-language one —
        # appending would leave both instructions in the prompt at once
        # ("write in the same language" AND "answer in English"), which
        # is contradictory and confuses small models. Byte-identical
        # prompt when output_language is None/"same".
        language_clause = (
            f"Translate where needed — answer entirely in "
            f"{output_language}."
        )
        system_prompt = system_prompt.replace(
            config.SUMMARY_LANGUAGE_CLAUSE, language_clause)
    return [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": (
            f"{task}\n\n"
            f"Document: {doc_name}\n"
            f"OCR text from page(s) {page_list}:\n\n"
            f"{source_text}"
        )},
    ]


def _stats_from(chunk) -> dict:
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


def _run(client: ollama.Client, model: str, messages: list[dict],
         emit: EventCallback, cancelled) -> tuple[str, str, dict]:
    chunks: list[str] = []
    thoughts: list[str] = []
    stats: dict = {}
    stream = client.chat(
        model=model,
        messages=messages,
        stream=True,
        options={"num_predict": config.SUMMARY_NUM_PREDICT,
                 "num_ctx": config.SUMMARY_NUM_CTX,
                 "temperature": config.SUMMARY_TEMPERATURE},
    )
    for chunk in stream:
        ocr_service.check_cancel(cancelled)
        message = getattr(chunk, "message", None)
        think = getattr(message, "thinking", None) or ""
        if think:
            thoughts.append(think)
            emit("summary_thinking", {"text": think})
        delta = getattr(message, "content", None) or ""
        if delta:
            chunks.append(delta)
            emit("summary_chunk", {"text": delta})
        if getattr(chunk, "done", False):
            stats = _stats_from(chunk)
    return "".join(chunks).strip(), "".join(thoughts).strip(), stats


def summarize(model: str, messages: list[dict], emit: EventCallback,
              cancelled=None) -> tuple[str, str, dict]:
    """Stream a summary; returns (text, thinking, stats)."""
    try:
        client = ollama.Client(
            host=db.effective_ollama_url(),
            timeout=config.SUMMARY_STREAM_IDLE_TIMEOUT,
        )
    except Exception as exc:
        raise OCRServiceError(f"Could not create Ollama client: {exc}") from exc

    ocr_service.unload_other_models(client, model, emit)
    if ocr_service.model_supports_thinking(client, model):
        emit("log", {"msg": f"{model} is a reasoning model — its thinking "
                            "is shown dimmed while it works."})
    try:
        text, thinking, stats = ocr_service.call_interruptible(
            lambda: _run(client, model, messages, emit, cancelled),
            cancelled, name=f"summary-{model}",
        )
    except OCRServiceError:
        raise
    except Exception as exc:
        ocr_service.check_cancel(cancelled)
        raise OCRServiceError(
            f"Summary failed with model {model!r}: {exc}") from exc
    if not text:
        raise OCRServiceError(
            f"{model} returned an empty summary. Try another model or style.")
    return text, thinking, stats
