"""Phase 4 — doc_stats: pure filesystem-size and s/page helpers behind
the document Details tab. No db/flask involved; every case builds its
own tmp_path tree."""

from __future__ import annotations

import doc_stats


def test_dir_size_sums_regular_files_non_recursive(tmp_path):
    d = tmp_path / "pages"
    d.mkdir()
    (d / "page_0001.png").write_bytes(b"a" * 100)
    (d / "page_0002.png").write_bytes(b"b" * 250)
    sub = d / "nested"
    sub.mkdir()
    (sub / "ignored.png").write_bytes(b"c" * 999)  # never recursed into

    assert doc_stats.dir_size(d) == 350


def test_dir_size_missing_directory_is_zero(tmp_path):
    assert doc_stats.dir_size(tmp_path / "does-not-exist") == 0


def test_dir_size_path_is_a_file_is_zero(tmp_path):
    """finding 12: passing a file (not a directory) must return 0, not
    raise NotADirectoryError out of os.scandir()."""
    f = tmp_path / "not-a-dir"
    f.write_bytes(b"x" * 10)
    assert doc_stats.dir_size(f) == 0


def test_original_size_finds_original_regardless_of_extension(tmp_path):
    (tmp_path / "original.pdf").write_bytes(b"x" * 12345)
    (tmp_path / "other.txt").write_bytes(b"y" * 999)

    assert doc_stats.original_size(tmp_path) == 12345


def test_original_size_missing_is_zero(tmp_path):
    assert doc_stats.original_size(tmp_path) == 0


def test_original_size_does_not_match_similarly_named_files(tmp_path):
    """finding 12: must match the exact "original" stem, not just a
    startswith("original") prefix — "originals.txt"/"original_backup.pdf"
    are not the upload."""
    (tmp_path / "originals.txt").write_bytes(b"z" * 5000)
    (tmp_path / "original_backup.pdf").write_bytes(b"z" * 6000)

    assert doc_stats.original_size(tmp_path) == 0


def test_storage_footprint_aggregates_all_three(tmp_path):
    (tmp_path / "original.pdf").write_bytes(b"x" * 1000)
    pages = tmp_path / "pages"
    pages.mkdir()
    (pages / "page_0001.png").write_bytes(b"p" * 2000)
    thumbs = tmp_path / "thumbs"
    thumbs.mkdir()
    (thumbs / "page_0001.png").write_bytes(b"t" * 300)

    footprint = doc_stats.storage_footprint(tmp_path)
    assert footprint == {
        "original_bytes": 1000,
        "pages_bytes": 2000,
        "thumbs_bytes": 300,
    }


def test_storage_footprint_missing_doc_dir_is_all_zero(tmp_path):
    footprint = doc_stats.storage_footprint(tmp_path / "missing")
    assert footprint == {
        "original_bytes": 0,
        "pages_bytes": 0,
        "thumbs_bytes": 0,
    }


def test_seconds_per_page_basic_math():
    assert doc_stats.seconds_per_page(10_000, 5) == 2.0


def test_seconds_per_page_none_ms_is_none():
    assert doc_stats.seconds_per_page(None, 5) is None


def test_seconds_per_page_zero_or_none_page_count_is_none():
    assert doc_stats.seconds_per_page(10_000, 0) is None
    assert doc_stats.seconds_per_page(10_000, None) is None


def test_format_bytes_units():
    assert doc_stats.format_bytes(None) == "–"
    assert doc_stats.format_bytes(500) == "500 B"
    assert doc_stats.format_bytes(2048) == "2.0 KB"
    assert doc_stats.format_bytes(5 * 1024 * 1024) == "5.0 MB"
