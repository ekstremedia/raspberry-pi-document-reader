"""In-process pub/sub broker bridging the worker thread to SSE clients.

The broker also caches per-document live state (phase, current page,
accumulated partial text of the in-flight page) so a client that connects
mid-job gets a complete snapshot before the live events resume.
"""

from __future__ import annotations

import queue
import threading

# Reserved broker key for system-wide events (job lifecycle, queue
# pause/resume, model pulls in Phase 5) — no real document ever has this
# id (AUTOINCREMENT starts at 1), so it can never collide with a
# per-document subscription.
GLOBAL_CHANNEL = 0


class EventBroker:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subscribers: dict[int, list[queue.Queue]] = {}
        self._live: dict[int, dict] = {}

    def subscribe(self, doc_id: int) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=1000)
        with self._lock:
            self._subscribers.setdefault(doc_id, []).append(q)
        return q

    def unsubscribe(self, doc_id: int, q: queue.Queue) -> None:
        with self._lock:
            subs = self._subscribers.get(doc_id)
            if subs and q in subs:
                subs.remove(q)
                if not subs:
                    del self._subscribers[doc_id]

    def publish(self, doc_id: int, kind: str, payload: dict) -> None:
        with self._lock:
            self._update_live(doc_id, kind, payload)
            subs = list(self._subscribers.get(doc_id, ()))
        for q in subs:
            try:
                q.put_nowait((kind, payload))
            except queue.Full:
                # A stalled client loses events but keeps its snapshot on
                # reconnect; never block the worker for it.
                pass

    def live_state(self, doc_id: int) -> dict:
        with self._lock:
            state = dict(self._live.get(doc_id, {}))
            # Copy the nested summaries too: the caller serializes this
            # while the worker may still be appending chunks.
            state["summaries"] = {
                sid: dict(entry)
                for sid, entry in (state.get("summaries") or {}).items()
            }
            return state

    def clear(self, doc_id: int) -> None:
        """Drop the OCR live state; running summaries keep theirs."""
        with self._lock:
            state = self._live.get(doc_id)
            if state is None:
                return
            if state.get("summaries"):
                for key in ("phase", "current", "total", "partial_page",
                            "partial_text", "partial_thinking", "run_id"):
                    state[key] = _BLANK[key]
            else:
                self._live.pop(doc_id, None)

    def _update_live(self, doc_id: int, kind: str, payload: dict) -> None:
        if doc_id == GLOBAL_CHANNEL:
            # Job lifecycle/pause events on the reserved channel are pure
            # broadcast — nothing ever "reconnects" to catch up on partial
            # OCR/summary state for it, so it must never accumulate one.
            return
        state = self._live.setdefault(doc_id, dict(_BLANK, summaries={}))
        if kind.startswith("summary_"):
            self._update_summary(state, kind, payload)
            return
        if "run_id" in payload:
            # Additive: lets a reconnecting client (and a future runs UI)
            # know which ocr_runs row the rest of this live state belongs
            # to, without changing how any existing field is interpreted.
            state["run_id"] = payload["run_id"]
        if kind == "progress":
            state["phase"] = payload.get("phase")
            state["current"] = payload.get("current", 0)
            state["total"] = payload.get("total", 0)
            if payload.get("phase") == "ocr":
                page = payload.get("current")
                if page != state["partial_page"]:
                    state["partial_page"] = page
                    state["partial_text"] = ""
                    state["partial_thinking"] = ""
        elif kind == "stream_chunk":
            if payload.get("page") == state["partial_page"]:
                state["partial_text"] += payload.get("text", "")
        elif kind == "thinking_chunk":
            if payload.get("page") == state["partial_page"]:
                state["partial_thinking"] += payload.get("text", "")
        elif kind == "page_done":
            if payload.get("page") == state["partial_page"]:
                state["partial_page"] = None
                state["partial_text"] = ""
                state["partial_thinking"] = ""
        elif kind in ("done", "error"):
            state["partial_page"] = None
            state["partial_text"] = ""
            state["partial_thinking"] = ""

    @staticmethod
    def _update_summary(state: dict, kind: str, payload: dict) -> None:
        """Track one in-flight summary per id so reconnects replay it."""
        summaries = state.setdefault("summaries", {})
        sid = payload.get("id")
        if sid is None:
            return
        if kind in ("summary_done", "summary_error"):
            summaries.pop(sid, None)
            return
        entry = summaries.setdefault(
            sid, {"id": sid, "model": payload.get("model"),
                  "status": "running", "text": "", "thinking": ""})
        if kind == "summary_status":
            entry["status"] = payload.get("status", entry["status"])
            entry["model"] = payload.get("model") or entry["model"]
        elif kind == "summary_chunk":
            entry["text"] += payload.get("text", "")
        elif kind == "summary_thinking":
            entry["thinking"] += payload.get("text", "")


_BLANK = {"phase": None, "current": 0, "total": 0, "partial_page": None,
          "partial_text": "", "partial_thinking": "", "run_id": None}

broker = EventBroker()
