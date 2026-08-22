"""Configuration constants for Pi Document Reader."""

from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
STORAGE_DIR = BASE_DIR / "storage"
DB_PATH = BASE_DIR / "documents.db"

OLLAMA_URL = "http://localhost:11434"

# Pseudo-model id for the classic CPU engine; never sent to Ollama.
TESSERACT_MODEL_ID = "tesseract"
TESSERACT_LANGS = "nor+eng"

# Tesseract is the default engine: ~1.4 s/page against 2-3 min/page for the
# vision models on this Pi. GLM-OCR stays one dropdown entry away.
DEFAULT_MODEL = TESSERACT_MODEL_ID

DPI_OPTIONS = [100, 150, 200, 300]
DEFAULT_DPI = 150

PDF_EXTENSIONS = frozenset({".pdf"})
IMAGE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".webp"})
SUPPORTED_EXTENSIONS = PDF_EXTENSIONS | IMAGE_EXTENSIONS

MAX_CONTENT_LENGTH = 100 * 1024 * 1024  # 100 MB uploads

THUMBNAIL_MAX_SIDE = 300

# Seconds. Model listing should fail fast.
MODEL_LIST_TIMEOUT = 10
# Seconds. A model pull can go tens of minutes without emitting a chunk
# during its sha256-verify/manifest phases on a multi-GB model — MODEL_
# LIST_TIMEOUT (10s) is far too tight for that and would abort a pull
# right near the end. Generous on purpose.
MODEL_PULL_IDLE_TIMEOUT = 300
# Seconds of silence between stream chunks before a page request is
# considered stuck. On this CPU the GLM-OCR vision prefill alone can take
# several minutes before the first token arrives, so this must be generous.
OCR_STREAM_IDLE_TIMEOUT = 600

# Seconds between SSE ":ping" comments; must stay under Apache's 60 s
# proxy idle timeout.
HEARTBEAT_SECONDS = 15

# Hard cap on generated tokens per page. Small OCR models can fall into
# infinite repetition loops on some pages; without a cap a page never ends.
OCR_NUM_PREDICT = 4096
# Context window per page request. Ollama's 4096 default is too tight for
# a page image plus a dense page of output.
OCR_NUM_CTX = 8192

# GLM-OCR's documented prompt convention: bare task identifier, no system
# prompt, image attached to the user message.
GLM_OCR_PROMPT = "Text Recognition:"

# Generic markdown-OCR prompts (from Local-OCR) for other vision models.
SYSTEM_PROMPT = (
    "Convert this image into Markdown text format. Your task is to perform "
    "high-accuracy Optical Character Recognition (OCR). Preserve the "
    "document's structure as accurately as possible: headers, lists, and "
    "tables. Do not add any greetings, explanations, or "
    "introductory/concluding remarks. Output only the raw recognized text."
)
USER_PROMPT = "Recognize this document page."

# ---------------------------------------------------------------- summaries

# A summary reads the first pages that actually carry text — enough for a
# document profile, and it always fits the context window on this CPU.
SUMMARY_PROFILE_PAGES = 3
SUMMARY_MAX_CHARS = 12000

SUMMARY_NUM_CTX = 8192
# Reasoning models spend part of this budget on hidden thinking, so leave
# room or their visible answer gets cut off.
SUMMARY_NUM_PREDICT = 2048
SUMMARY_TEMPERATURE = 0.2
SUMMARY_STREAM_IDLE_TIMEOUT = 300

# OCR-only models (matched by prefix) never appear in the summary dropdown.
SUMMARY_EXCLUDE_MODELS = ("glm-ocr",)

# Kept as its own constant so build_messages can swap it for a
# target-language clause rather than doing a fragile str.replace on
# prose embedded in SUMMARY_SYSTEM_PROMPT.
SUMMARY_LANGUAGE_CLAUSE = "Write in the same language as the document."

SUMMARY_SYSTEM_PROMPT = (
    "You are a document analyst. You are given text extracted from the "
    "first pages of a scanned document by OCR, so it may contain small "
    "recognition errors. Answer only from that text — never invent facts. "
    f"{SUMMARY_LANGUAGE_CLAUSE} Be concise and use "
    "Markdown. Do not add greetings or remarks about your task."
)

# Curated output-language choices for the summary launcher. Display names
# double as prompt tokens, so adding a language is one line here. "Same as
# document" is not in this list — it is represented by output_language=None.
SUMMARY_OUTPUT_LANGUAGES = ["Norwegian", "English"]

# Ordered: the first entry is the default preset in the UI.
SUMMARY_PRESETS = {
    "profile": {
        "label": "Document profile",
        "prompt": (
            "Profile this document. Use these Markdown headings, and skip "
            "any heading the text does not support:\n"
            "**Type** — what kind of document this is.\n"
            "**Parties** — sender/issuer and recipient.\n"
            "**Dates** — every date that matters.\n"
            "**References** — invoice/case/order numbers, IDs.\n"
            "**Key figures** — amounts, totals, quantities.\n"
            "**Summary** — one short paragraph on what it says."
        ),
    },
    "brief": {
        "label": "Brief summary",
        "prompt": "Summarize this document in at most five sentences.",
    },
    "bullets": {
        "label": "Key points",
        "prompt": (
            "List the key points of this document as Markdown bullets, "
            "most important first, at most eight bullets."
        ),
    },
    "facts": {
        "label": "Facts & figures",
        "prompt": (
            "Extract every concrete fact from this document — names, dates, "
            "amounts, identifiers, addresses — as a Markdown table with "
            "'Field' and 'Value' columns."
        ),
    },
    "translate": {
        "label": "Translate",
        "prompt": (
            "Translate the source pages faithfully into the target "
            "language. Preserve the document's structure — headings, "
            "lists, tables, paragraph breaks — exactly as it appears in "
            "the source. Do not summarize, shorten, or omit anything; "
            "translate the full text."
        ),
    },
}
DEFAULT_SUMMARY_PRESET = "profile"

# Requires a non-"same as document" output_language — see routes.summarize.
TRANSLATE_PRESET = "translate"
