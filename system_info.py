"""Pi/system health snapshot for the About page.

Every reader here degrades gracefully: a missing ``vcgencmd``, a stopped
Ollama, or an unreadable ``/proc`` file yields ``None``/an empty value
rather than raising — the About page is meant to keep working when the
box it's describing is half-broken. Framework-free (no db/flask
imports beyond ``config`` for the storage path) so it can be
unit-tested with monkeypatched subprocess/file reads, like
``doc_stats.py``.
"""

from __future__ import annotations

import functools
import os
import platform
import shutil
import socket
import subprocess
import threading
from pathlib import Path

import ollama

import config
import doc_stats


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None


def _run(cmd: list[str], timeout: float = 5.0) -> str | None:
    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip()


def pi_model() -> str | None:
    text = _read_text(Path("/proc/device-tree/model"))
    return text.rstrip("\x00").strip() if text else None


def hostname() -> str:
    return socket.gethostname()


def os_release() -> str | None:
    text = _read_text(Path("/etc/os-release"))
    if not text:
        return None
    for line in text.splitlines():
        if line.startswith("PRETTY_NAME="):
            return line.split("=", 1)[1].strip().strip('"')
    return None


def kernel_version() -> str:
    return platform.release()


# ARM "CPU part" (from /proc/cpuinfo) -> core name, for the boards this
# app actually runs on — a Pi 5's /proc/cpuinfo has neither "model name"
# nor "hardware" (x86/older-Pi fields), only a per-core "CPU part" and a
# board-level "Model" line (F5).
_ARM_CPU_PARTS = {
    "0xd03": "Cortex-A53",   # Pi 3
    "0xd08": "Cortex-A72",   # Pi 4
    "0xd0b": "Cortex-A76",   # Pi 5
}


def cpu_model() -> str | None:
    text = _read_text(Path("/proc/cpuinfo"))
    if not text:
        return None
    model_name: str | None = None
    board_model: str | None = None
    cpu_part: str | None = None
    for line in text.splitlines():
        lower = line.lower()
        if lower.startswith(("model name", "hardware")):
            parts = line.split(":", 1)
            if len(parts) == 2 and model_name is None:
                model_name = parts[1].strip()
        elif lower.startswith("model") and model_name is None:
            parts = line.split(":", 1)
            if len(parts) == 2 and board_model is None:
                board_model = parts[1].strip()
        elif lower.startswith("cpu part"):
            parts = line.split(":", 1)
            if len(parts) == 2 and cpu_part is None:
                cpu_part = parts[1].strip().lower()
    if model_name:
        return model_name
    core = _ARM_CPU_PARTS.get(cpu_part)
    if board_model and core:
        return f"{board_model} ({core})"
    if board_model:
        return board_model
    if core:
        return core
    # Last resort: at least report the architecture (uname -m) rather
    # than None on a box /proc/cpuinfo says nothing useful about.
    return platform.machine() or None


def cpu_count() -> int:
    return os.cpu_count() or 1


def load_average() -> list[float] | None:
    text = _read_text(Path("/proc/loadavg"))
    if not text:
        return None
    try:
        parts = text.split()
        return [float(parts[0]), float(parts[1]), float(parts[2])]
    except (ValueError, IndexError):
        return None


def _parse_meminfo() -> dict[str, int]:
    """kB values keyed by field name, from ``/proc/meminfo``."""
    text = _read_text(Path("/proc/meminfo"))
    result: dict[str, int] = {}
    if not text:
        return result
    for line in text.splitlines():
        if ":" not in line:
            continue
        key, _, rest = line.partition(":")
        bits = rest.strip().split()
        if bits and bits[0].isdigit():
            result[key.strip()] = int(bits[0])
    return result


def memory_info() -> dict:
    """RAM figures in MB: total/used/available, and swap total/used —
    ``used`` is derived as ``total - available`` (the "how full does the
    box feel" number), not ``total - free`` (which ignores reclaimable
    cache and looks alarmingly high on a healthy Pi)."""
    mem = _parse_meminfo()
    total = mem.get("MemTotal", 0)
    available = mem.get("MemAvailable", 0)
    used = max(total - available, 0) if total else 0
    swap_total = mem.get("SwapTotal", 0)
    swap_free = mem.get("SwapFree", 0)
    swap_used = max(swap_total - swap_free, 0) if swap_total else 0
    return {
        "total_mb": round(total / 1024) if total else None,
        "used_mb": round(used / 1024) if total else None,
        "available_mb": round(available / 1024) if total else None,
        "swap_total_mb": round(swap_total / 1024) if swap_total else 0,
        "swap_used_mb": round(swap_used / 1024) if swap_total else 0,
    }


def disk_usage(path: Path) -> dict | None:
    try:
        usage = shutil.disk_usage(path)
    except OSError:
        return None
    return {"total_bytes": usage.total, "used_bytes": usage.used,
            "free_bytes": usage.free}


def storage_content_bytes(path: Path) -> int:
    """Actual on-disk bytes of everything under ``path`` (F6) —
    ``shutil.disk_usage(config.STORAGE_DIR)`` reports the whole
    filesystem storage/ happens to live on, not what storage/ itself
    holds. Recursive (``doc_stats.dir_size`` walks subdirectories), so
    this correctly sums every ``<doc_id>/pages/``, ``<doc_id>/thumbs/``,
    etc. under it. Computed fresh on every call — storage/ is modest in
    size on this box, so no caching is needed beyond "once per
    snapshot() call", which this already is.
    """
    return doc_stats.dir_size(path)


def uptime_seconds() -> float | None:
    text = _read_text(Path("/proc/uptime"))
    if not text:
        return None
    try:
        return float(text.split()[0])
    except (ValueError, IndexError):
        return None


def soc_temperature_c() -> float | None:
    """``vcgencmd measure_temp``, falling back to the thermal-zone sysfs
    file (works on non-Pi hardware too, and when vcgencmd is missing)."""
    out = _run(["vcgencmd", "measure_temp"])
    if out and out.startswith("temp="):
        try:
            return float(out[len("temp="):].rstrip("'C"))
        except ValueError:
            pass
    text = _read_text(Path("/sys/class/thermal/thermal_zone0/temp"))
    if text:
        try:
            return round(int(text) / 1000, 1)
        except ValueError:
            return None
    return None


# Bit positions from ``vcgencmd get_throttled``'s documented hex bitmask.
_THROTTLE_FLAGS = {
    0: "under-voltage now",
    1: "arm frequency capped now",
    2: "currently throttled",
    3: "soft temperature limit active",
    16: "under-voltage has occurred",
    17: "arm frequency capping has occurred",
    18: "throttling has occurred",
    19: "soft temperature limit has occurred",
}


def throttle_flags() -> list[str] | None:
    """Decoded ``vcgencmd get_throttled`` bits — ``None`` (not ``[]``)
    when vcgencmd itself is unavailable, so the caller can tell "nothing
    is wrong" apart from "could not check"."""
    out = _run(["vcgencmd", "get_throttled"])
    if not out or "=" not in out:
        return None
    try:
        value = int(out.split("=", 1)[1], 16)
    except ValueError:
        return None
    return [label for bit, label in _THROTTLE_FLAGS.items() if value & (1 << bit)]


def gunicorn_info() -> dict:
    return {"pid": os.getpid(), "threads": threading.active_count()}


@functools.lru_cache(maxsize=1)
def tesseract_version() -> str | None:
    """Immutable for the life of this process — cached (finding 10) so
    the About page's 5s poll doesn't shell out to ``tesseract
    --version`` every single time. Tests that monkeypatch subprocess
    must call ``tesseract_version.cache_clear()`` first to see it.
    """
    out = _run(["tesseract", "--version"])
    return out.splitlines()[0] if out else None


@functools.lru_cache(maxsize=1)
def git_revision() -> str:
    """Immutable for the life of this process — cached for the same
    reason as ``tesseract_version()`` (finding 10). Tests that
    monkeypatch subprocess must call ``git_revision.cache_clear()``
    first to see it.
    """
    out = _run(["git", "rev-parse", "--short", "HEAD"], timeout=3)
    return out or "unknown"


def ollama_health(url: str) -> dict:
    """Version string + resident models — kept in its own try/except so
    a stopped Ollama blanks out only this one field, never the rest of
    the About page."""
    try:
        client = ollama.Client(host=url, timeout=5)
    except Exception:
        return {"version": None, "resident": []}
    version = None
    try:
        resp = client._client.get("/api/version")
        if resp.status_code == 200:
            version = resp.json().get("version")
    except Exception:
        pass
    resident = []
    try:
        for m in client.ps().models:
            resident.append({
                "model": getattr(m, "model", None),
                "size_mb": round((getattr(m, "size", None) or 0) / 1e6),
                "expires_at": str(getattr(m, "expires_at", None) or "") or None,
            })
    except Exception:
        pass
    return {"version": version, "resident": resident}


def snapshot(ollama_url: str) -> dict:
    """Everything the About page needs, in one call."""
    return {
        "pi_model": pi_model(),
        "hostname": hostname(),
        "os_release": os_release(),
        "kernel": kernel_version(),
        "cpu_model": cpu_model(),
        "cpu_count": cpu_count(),
        "load_average": load_average(),
        "memory": memory_info(),
        "disk_root": disk_usage(Path("/")),
        "disk_storage": {
            "content_bytes": storage_content_bytes(config.STORAGE_DIR)
        },
        "uptime_seconds": uptime_seconds(),
        "temperature_c": soc_temperature_c(),
        "throttle_flags": throttle_flags(),
        "gunicorn": gunicorn_info(),
        "tesseract_version": tesseract_version(),
        "git_revision": git_revision(),
        "ollama": ollama_health(ollama_url),
    }
