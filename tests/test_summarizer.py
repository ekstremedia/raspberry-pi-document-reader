"""build_messages: the language clause REPLACES the same-language clause
when an output_language is chosen (never appended alongside it — that
would leave contradictory instructions in the prompt), and the system
prompt is byte-identical to today's when it is not (Phase 6)."""

from __future__ import annotations

import config
import summarizer


def _system(messages):
    return messages[0]["content"]


def test_build_messages_same_language_is_byte_identical():
    messages = summarizer.build_messages(
        "profile", None, "a.pdf", [1], "some text")
    assert _system(messages) == config.SUMMARY_SYSTEM_PROMPT


def test_build_messages_same_language_explicit_none_matches_default():
    with_none = summarizer.build_messages(
        "profile", None, "a.pdf", [1], "some text", output_language=None)
    without_arg = summarizer.build_messages(
        "profile", None, "a.pdf", [1], "some text")
    assert with_none == without_arg


def test_build_messages_replaces_language_clause_when_set():
    messages = summarizer.build_messages(
        "profile", None, "a.pdf", [1], "some text",
        output_language="English")
    system = _system(messages)
    assert system != config.SUMMARY_SYSTEM_PROMPT
    assert "answer entirely in English" in system
    # The same-language instruction must be gone, not just supplemented —
    # leaving both is a contradictory instruction to the model.
    assert "same language as the document" not in system
    assert config.SUMMARY_LANGUAGE_CLAUSE not in system


def test_build_messages_same_sentinel_matches_default():
    # Nothing in the app can pass the literal string "same" today (routes
    # validates against config.SUMMARY_OUTPUT_LANGUAGES and maps empty to
    # None), but build_messages should be safe called standalone with it.
    lower = summarizer.build_messages(
        "profile", None, "a.pdf", [1], "some text", output_language="same")
    upper = summarizer.build_messages(
        "profile", None, "a.pdf", [1], "some text", output_language="Same")
    assert _system(lower) == config.SUMMARY_SYSTEM_PROMPT
    assert _system(upper) == config.SUMMARY_SYSTEM_PROMPT


def test_build_messages_different_languages_differ():
    en = summarizer.build_messages(
        "profile", None, "a.pdf", [1], "some text",
        output_language="English")
    no = summarizer.build_messages(
        "profile", None, "a.pdf", [1], "some text",
        output_language="Norwegian")
    assert _system(en) != _system(no)
    assert "same language as the document" not in _system(en)
    assert "same language as the document" not in _system(no)
