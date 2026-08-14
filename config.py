"""Configuration constants for Pi Document Reader."""

from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
STORAGE_DIR = BASE_DIR / "storage"
DB_PATH = BASE_DIR / "documents.db"

OLLAMA_URL = "http://localhost:11434"
DEFAULT_MODEL = "glm-ocr:q8_0"

# Pseudo-model id for the classic CPU engine; never sent to Ollama.
TESSERACT_MODEL_ID = "tesseract"
TESSERACT_LANGS = "nor+eng"

DPI_OPTIONS = [100, 150, 200, 300]
DEFAULT_DPI = 150

PDF_EXTENSIONS = frozenset({".pdf"})
IMAGE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".webp"})
SUPPORTED_EXTENSIONS = PDF_EXTENSIONS | IMAGE_EXTENSIONS

MAX_CONTENT_LENGTH = 100 * 1024 * 1024  # 100 MB uploads

THUMBNAIL_MAX_SIDE = 300

# Seconds. Model listing should fail fast.
MODEL_LIST_TIMEOUT = 10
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
