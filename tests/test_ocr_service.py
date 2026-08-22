"""ocr_service: final-chunk stats extraction (mirrors summarizer's) and
the render-cache decision logic that lets a same-dpi run skip re-rendering
a PDF's pages."""

from __future__ import annotations

import ocr_service


class FakeMessage:
    def __init__(self, content="", thinking=""):
        self.content = content
        self.thinking = thinking


class FakeChunk:
    def __init__(self, message=None, done=False, **stats):
        self.message = message
        self.done = done
        for key, value in stats.items():
            setattr(self, key, value)


class FakeClient:
    def __init__(self, chunks):
        self._chunks = chunks

    def chat(self, **kwargs):
        return iter(self._chunks)


def test_stats_from_extracts_final_chunk_fields():
    chunk = FakeChunk(
        done=True,
        prompt_eval_count=12, eval_count=34,
        total_duration=5_000_000_000, load_duration=1_000_000_000,
        prompt_eval_duration=500_000_000, eval_duration=3_500_000_000,
    )
    stats = ocr_service._stats_from(chunk)
    assert stats == {
        "prompt_tokens": 12, "eval_tokens": 34,
        "total_ms": 5000, "load_ms": 1000,
        "prompt_ms": 500, "eval_ms": 3500,
    }


def test_stats_from_missing_fields_are_none():
    chunk = FakeChunk(done=True)
    stats = ocr_service._stats_from(chunk)
    assert stats == {
        "prompt_tokens": None, "eval_tokens": None,
        "total_ms": None, "load_ms": None,
        "prompt_ms": None, "eval_ms": None,
    }


def test_ocr_page_ollama_returns_text_and_final_chunk_stats(tmp_path):
    chunks = [
        FakeChunk(message=FakeMessage(content="Hello ")),
        FakeChunk(message=FakeMessage(content="world")),
        # A non-final chunk with junk 'done'-like fields must not leak in.
        FakeChunk(message=FakeMessage(thinking="pondering")),
        FakeChunk(message=FakeMessage(content=""), done=True,
                  prompt_eval_count=12, eval_count=34,
                  total_duration=5_000_000_000, load_duration=1_000_000_000,
                  prompt_eval_duration=500_000_000,
                  eval_duration=3_500_000_000),
    ]
    client = FakeClient(chunks)
    events = []

    def emit(kind, payload):
        events.append((kind, payload))

    image_path = tmp_path / "page_0001.png"
    image_path.write_bytes(b"fake-png")

    text, stats = ocr_service._ocr_page_ollama(
        client, "some-vision-model", image_path, 1, emit)

    assert text == "Hello world"
    assert stats["prompt_tokens"] == 12
    assert stats["eval_tokens"] == 34
    assert stats["total_ms"] == 5000
    assert stats["load_ms"] == 1000
    assert stats["prompt_ms"] == 500
    assert stats["eval_ms"] == 3500
    assert ("stream_chunk", {"page": 1, "text": "Hello "}) in events
    assert ("thinking_chunk", {"page": 1, "text": "pondering"}) in events


def test_ocr_page_ollama_no_final_done_chunk_yields_empty_stats(tmp_path):
    chunks = [FakeChunk(message=FakeMessage(content="partial"))]
    client = FakeClient(chunks)
    image_path = tmp_path / "page_0001.png"
    image_path.write_bytes(b"fake-png")

    text, stats = ocr_service._ocr_page_ollama(
        client, "some-vision-model", image_path, 1, lambda *a: None)
    assert text == "partial"
    assert stats == {}


# ---------------------------------------------------------------- render cache


def _dirs(tmp_path):
    pages_dir = tmp_path / "pages"
    thumbs_dir = tmp_path / "thumbs"
    pages_dir.mkdir()
    thumbs_dir.mkdir()
    return pages_dir, thumbs_dir


def _write_pages(pages_dir, thumbs_dir, count):
    for n in range(1, count + 1):
        (pages_dir / f"page_{n:04d}.png").write_bytes(b"x")
        (thumbs_dir / f"page_{n:04d}.png").write_bytes(b"x")


def test_cached_render_hits_on_matching_dpi(tmp_path):
    pages_dir, thumbs_dir = _dirs(tmp_path)
    _write_pages(pages_dir, thumbs_dir, 3)
    ocr_service.record_render(pages_dir, 150, 3)
    assert ocr_service.cached_render(pages_dir, thumbs_dir, 150) == 3


def test_cached_render_misses_on_dpi_mismatch(tmp_path):
    pages_dir, thumbs_dir = _dirs(tmp_path)
    _write_pages(pages_dir, thumbs_dir, 3)
    ocr_service.record_render(pages_dir, 150, 3)
    assert ocr_service.cached_render(pages_dir, thumbs_dir, 300) is None


def test_cached_render_misses_with_no_marker(tmp_path):
    pages_dir, thumbs_dir = _dirs(tmp_path)
    assert ocr_service.cached_render(pages_dir, thumbs_dir, 150) is None


def test_cached_render_misses_with_corrupt_marker(tmp_path):
    pages_dir, thumbs_dir = _dirs(tmp_path)
    (pages_dir / "render.json").write_text("not json", encoding="utf-8")
    assert ocr_service.cached_render(pages_dir, thumbs_dir, 150) is None


def test_cached_render_misses_when_a_page_file_is_gone(tmp_path):
    pages_dir, thumbs_dir = _dirs(tmp_path)
    _write_pages(pages_dir, thumbs_dir, 3)
    ocr_service.record_render(pages_dir, 150, 3)
    (pages_dir / "page_0002.png").unlink()
    assert ocr_service.cached_render(pages_dir, thumbs_dir, 150) is None


def test_cached_render_misses_when_a_thumb_file_is_gone(tmp_path):
    """finding 7: a missing thumbnail must also invalidate the cache hit —
    document.js only ever sets a thumbnail cell's img.src once, from the
    'page_rendered' event, so a missing thumb would otherwise leave a
    permanently blank grid cell."""
    pages_dir, thumbs_dir = _dirs(tmp_path)
    _write_pages(pages_dir, thumbs_dir, 3)
    ocr_service.record_render(pages_dir, 150, 3)
    (thumbs_dir / "page_0002.png").unlink()
    assert ocr_service.cached_render(pages_dir, thumbs_dir, 150) is None


def test_render_pdf_invalidates_marker_before_rendering(tmp_path, monkeypatch):
    """finding 3: render_pdf must unlink any existing render.json before
    touching page 1, so a cancelled/failed re-render at a new dpi never
    leaves the old marker validating a now-mixed-dpi page set."""
    pages_dir, thumbs_dir = _dirs(tmp_path)
    ocr_service.record_render(pages_dir, 150, 3)
    assert (pages_dir / "render.json").exists()

    class BoomPdf:
        needs_pass = False
        page_count = 1

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def load_page(self, index):
            raise RuntimeError("boom")

    monkeypatch.setattr(ocr_service.pymupdf, "open", lambda path: BoomPdf())

    try:
        ocr_service.render_pdf(
            tmp_path / "original.pdf", 300, pages_dir, thumbs_dir,
            lambda kind, payload: None,
        )
    except ocr_service.OCRServiceError:
        pass

    assert not (pages_dir / "render.json").exists()


# ------------------------------------------------------ recognize_images


def test_recognize_images_tesseract_uses_langs_argv_and_reports_ms(
        tmp_path, monkeypatch):
    """finding 6(c): recognize_images' Tesseract branch must pass the
    caller's langs through to `tesseract -l <langs>` argv, and report a
    per-page wall-clock ms via the 5-arg page_done contract."""
    image_path = tmp_path / "page_0001.png"
    image_path.write_bytes(b"fake-png")

    calls = []

    class FakeResult:
        returncode = 0
        stdout = "recognized text"
        stderr = ""

    def fake_run(argv, capture_output=True, text=True, timeout=120):
        calls.append(argv)
        return FakeResult()

    monkeypatch.setattr(ocr_service.subprocess, "run", fake_run)

    page_done_calls = []

    def page_done(page_no, status, text, stats, ms):
        page_done_calls.append((page_no, status, text, stats, ms))

    results = ocr_service.recognize_images(
        "tesseract", [image_path], lambda kind, payload: None, page_done,
        langs="nor+eng",
    )

    assert results == ["recognized text"]
    assert calls == [["tesseract", str(image_path), "-", "-l", "nor+eng"]]
    assert len(page_done_calls) == 1
    page_no, status, text, stats, ms = page_done_calls[0]
    assert (page_no, status, text) == (1, "done", "recognized text")
    assert stats == {}
    assert isinstance(ms, int) and ms >= 0


def test_recognize_images_tesseract_defaults_langs_when_none_given(
        tmp_path, monkeypatch):
    image_path = tmp_path / "page_0001.png"
    image_path.write_bytes(b"fake-png")

    calls = []

    class FakeResult:
        returncode = 0
        stdout = "x"
        stderr = ""

    monkeypatch.setattr(
        ocr_service.subprocess, "run",
        lambda argv, **kw: calls.append(argv) or FakeResult(),
    )

    ocr_service.recognize_images(
        "tesseract", [image_path], lambda kind, payload: None,
        lambda *a: None,
    )
    assert calls[0][-1] == ocr_service.config.TESSERACT_LANGS


def test_recognize_images_ollama_falls_back_to_wall_clock_with_no_done_chunk(
        tmp_path, monkeypatch):
    """Coordinator follow-up to F3/F15: glm-ocr:q8_0 on Ollama 0.32.11
    was observed (2026-08-22, runs 17/18 on doc 903) ending its chat
    stream on a natural stop without ever sending a done=True chunk at
    all (307 chunks, all done=False) — not just missing token counts.
    recognize_images' Ollama branch must still report a real per-page
    ms via wall clock in that case, with stats staying {} (tokens
    genuinely unknown, never fabricated)."""
    image_path = tmp_path / "page_0001.png"
    image_path.write_bytes(b"fake-png")

    chunks = [FakeChunk(message=FakeMessage(content="partial text"))]
    fake_client = FakeClient(chunks)
    monkeypatch.setattr(ocr_service.db, "effective_ollama_url",
                        lambda: "http://localhost:11434")
    monkeypatch.setattr(ocr_service.ollama, "Client", lambda **kw: fake_client)

    # A deterministic, always-advancing clock so the wall-clock fallback
    # is provably positive rather than incidentally >= 0 on a fast box.
    clock = [100.0]

    def fake_monotonic():
        clock[0] += 0.05
        return clock[0]

    monkeypatch.setattr(ocr_service.time, "monotonic", fake_monotonic)

    page_done_calls = []

    def page_done(page_no, status, text, stats, ms):
        page_done_calls.append((page_no, status, text, stats, ms))

    results = ocr_service.recognize_images(
        "some-vision-model", [image_path], lambda kind, payload: None,
        page_done,
    )

    assert results == ["partial text"]
    assert len(page_done_calls) == 1
    page_no, status, text, stats, ms = page_done_calls[0]
    assert (page_no, status, text) == (1, "done", "partial text")
    assert stats == {}
    assert isinstance(ms, int) and ms > 0


# ------------------------------------------------------- tesseract_list_langs


def test_tesseract_list_langs_strips_banner_line(monkeypatch):
    """`tesseract --list-langs`'s first line is a banner ("List of
    available languages...."), not a language code — it must never leak
    into the Settings page's checkbox list."""
    class FakeResult:
        returncode = 0
        stdout = "List of available languages (3):\neng\nnor\nosd\n"

    monkeypatch.setattr(ocr_service.subprocess, "run",
                        lambda *a, **k: FakeResult())
    assert ocr_service.tesseract_list_langs() == ["eng", "nor", "osd"]


def test_tesseract_list_langs_empty_on_nonzero_exit(monkeypatch):
    class FakeResult:
        returncode = 1
        stdout = ""

    monkeypatch.setattr(ocr_service.subprocess, "run",
                        lambda *a, **k: FakeResult())
    assert ocr_service.tesseract_list_langs() == []


def test_tesseract_list_langs_empty_when_binary_missing(monkeypatch):
    def raise_missing(*a, **k):
        raise FileNotFoundError("no such file")

    monkeypatch.setattr(ocr_service.subprocess, "run", raise_missing)
    assert ocr_service.tesseract_list_langs() == []


# --------------------------------------------------------- capabilities cache


class _FakeShowClient:
    def __init__(self, responses):
        self._responses = list(responses)

    def show(self, model):
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class _FakeShowInfo:
    def __init__(self, capabilities):
        self.capabilities = capabilities


def test_model_capabilities_caches_a_successful_lookup(monkeypatch):
    ocr_service._capabilities_cache.clear()
    client = _FakeShowClient([_FakeShowInfo(["vision"])])
    assert ocr_service.model_capabilities(client, "m") == ["vision"]
    # Second call must not touch client.show() again — cached.
    assert ocr_service.model_capabilities(client, "m") == ["vision"]
    ocr_service._capabilities_cache.clear()


def test_model_capabilities_does_not_cache_a_failed_lookup(monkeypatch):
    """finding 12: a transient show() failure must not wedge every
    later caller behind an empty [] for the rest of the process — the
    very next call retries instead of trusting the cache."""
    ocr_service._capabilities_cache.clear()
    client = _FakeShowClient([RuntimeError("boom"), _FakeShowInfo(["thinking"])])
    assert ocr_service.model_capabilities(client, "m") == []
    assert "m" not in ocr_service._capabilities_cache
    assert ocr_service.model_capabilities(client, "m") == ["thinking"]
    assert ocr_service._capabilities_cache["m"] == ["thinking"]
    ocr_service._capabilities_cache.clear()


def test_invalidate_all_capabilities_clears_the_whole_cache():
    ocr_service._capabilities_cache["a"] = ["vision"]
    ocr_service._capabilities_cache["b"] = ["thinking"]
    ocr_service.invalidate_all_capabilities()
    assert ocr_service._capabilities_cache == {}
