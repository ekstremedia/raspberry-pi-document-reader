"""In-process pub/sub broker bridging the worker thread to SSE clients.

The broker also caches per-document live state (phase, current page,
accumulated partial text of the in-flight page) so a client that connects
mid-job gets a complete snapshot before the live events resume.
"""

from __future__ import annotations

import queue
import threading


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
            return dict(self._live.get(doc_id, {}))

    def clear(self, doc_id: int) -> None:
        with self._lock:
            self._live.pop(doc_id, None)

    def _update_live(self, doc_id: int, kind: str, payload: dict) -> None:
        state = self._live.setdefault(
            doc_id, {"phase": None, "current": 0, "total": 0,
                     "partial_page": None, "partial_text": "",
                     "partial_thinking": ""}
        )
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


broker = EventBroker()
