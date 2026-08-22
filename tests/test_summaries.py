"""summaries CRUD: the new output_language/source_run_id/rating/notes
columns, and that existing positional callers are unaffected (F8)."""

from __future__ import annotations

import db


def test_create_summary_existing_callers_unaffected(fresh_db):
    doc_id = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    # routes.py calls this positionally with exactly these four args.
    summary_id = db.create_summary(doc_id, "qwen3:1.7b", "profile", "")
    row = db.get_summary(summary_id)
    assert row["output_language"] is None
    assert row["source_run_id"] is None
    assert row["rating"] is None
    assert row["notes"] is None


def test_create_summary_with_new_fields(fresh_db):
    doc_id = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    run_id = db.create_ocr_run(doc_id, "tesseract", "tesseract", 150)
    summary_id = db.create_summary(
        doc_id, "qwen3:1.7b", "profile", None,
        output_language="nb", source_run_id=run_id,
    )
    row = db.get_summary(summary_id)
    assert row["output_language"] == "nb"
    assert row["source_run_id"] == run_id


def test_summary_rating_and_notes(fresh_db):
    doc_id = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    summary_id = db.create_summary(doc_id, "qwen3:1.7b", "profile", None)
    db.set_summary_rating(summary_id, 5)
    db.set_summary_notes(summary_id, "spot on")
    row = db.get_summary(summary_id)
    assert row["rating"] == 5
    assert row["notes"] == "spot on"
