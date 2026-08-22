"""Server-side statistics for the document Details tab.

Everything here is a pure function over a filesystem path or plain
numbers — no db/flask imports — so it can be unit-tested with a tmp_path
directory instead of a real document.
"""

from __future__ import annotations

import os
from pathlib import Path


def dir_size(path: Path, *, exclude: set[str] | None = None) -> int:
    """Total bytes of every regular file under ``path``, recursing into
    subdirectories.

    Recursion matters for two different callers: ``pages/``/``thumbs/``
    are always flat (so recursing into them changes nothing), but
    ``config.STORAGE_DIR`` itself is ``<doc_id>/pages/``,
    ``<doc_id>/thumbs/`` all the way down — F6 needs this same function
    to walk that too, to report storage/'s actual content size rather
    than the whole filesystem's usage (``shutil.disk_usage``).

    ``0`` if the directory does not exist or is not actually a directory
    (e.g. a caller accidentally passing a file path — ``os.scandir``
    would raise ``NotADirectoryError`` rather than return 0 for that
    case). ``exclude`` skips regular files by name at any depth (F14 —
    ``pages/render.json`` is a cache marker, not recognized page
    content, and must not count towards the pages footprint).
    """
    if not path.is_dir():
        return 0
    exclude = exclude or frozenset()
    total = 0
    with os.scandir(path) as entries:
        for entry in entries:
            if entry.is_dir(follow_symlinks=False):
                total += dir_size(Path(entry.path), exclude=exclude)
            elif entry.is_file() and entry.name not in exclude:
                total += entry.stat().st_size
    return total


def original_size(doc_dir: Path) -> int:
    """Size of ``original.*`` directly under ``doc_dir`` — the extension
    varies by upload, so this scans rather than assumes one. Matches the
    filename *stem* exactly (``original.pdf``, not ``originals.txt`` or
    ``original_backup.pdf``) — a plain ``startswith("original")`` would
    wrongly pick up either of those.
    """
    if not doc_dir.exists():
        return 0
    with os.scandir(doc_dir) as entries:
        for entry in entries:
            if entry.is_file() and Path(entry.name).stem == "original":
                return entry.stat().st_size
    return 0


def storage_footprint(doc_dir: Path) -> dict:
    """On-disk footprint of one document's ``storage/<id>/`` directory,
    split the way the Details tab shows it: original upload vs. rendered
    pages vs. thumbnails.
    """
    return {
        "original_bytes": original_size(doc_dir),
        # render.json is a cache marker (the render's DPI/page-count
        # key), not recognized page content — exclude it here (F14).
        "pages_bytes": dir_size(doc_dir / "pages", exclude={"render.json"}),
        "thumbs_bytes": dir_size(doc_dir / "thumbs"),
    }


def seconds_per_page(ms: int | None, page_count: int | None) -> float | None:
    """``ms`` spent divided across ``page_count`` pages, in seconds —
    ``None`` if either input is missing/zero rather than raising or
    silently returning 0, which would read as "instant".
    """
    if ms is None or not page_count:
        return None
    return (ms / 1000) / page_count


def format_bytes(n: int | None) -> str:
    """Human-readable byte count — B/KB/MB/GB, one decimal past KB.

    The loop always returns before falling off the end: the last unit,
    "GB", matches its own ``unit == "GB"`` branch unconditionally, so
    there is nothing left to reach afterwards.
    """
    if n is None:
        return "–"
    size = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
