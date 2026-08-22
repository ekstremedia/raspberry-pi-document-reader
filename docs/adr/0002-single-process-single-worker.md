# 0002. Single process, single worker, one resident model

## Status

Accepted.

## Context

The app needs to: serve HTTP/SSE to a browser, run OCR/summary jobs
against local models, and keep every open document page's live view in
sync with whatever the background job is doing right now. It runs
entirely on one Raspberry Pi 5 (8 GB RAM) alongside Ollama, Apache, and
whatever desktop session is on the box.

Two temptations exist and were both rejected:

1. **Multiple gunicorn worker processes**, for HTTP concurrency/
   resilience. Rejected because the job queue (`worker._queue`) and the
   SSE event broker (`events.broker`) are plain in-process Python objects.
   A second process would get its own, disconnected copies of both:
   uploads routed to worker A's queue would never be seen by worker B's
   broker, so a client connected to the "wrong" process would never see
   its own document's progress. Moving the queue/broker out-of-process
   (Redis, a real message queue) would fix that, but is unjustified
   infrastructure for one Pi serving one browser at a time.
2. **Concurrent job processing** (more than one OCR/summary/pull running
   at once). Rejected because the actual bottleneck is not HTTP
   concurrency but the CPU and the RAM behind Ollama: the OCR/LLM models
   saturate all four Pi cores per job, and — more sharply — Ollama on a
   CPU host is willing to hold multiple models resident at once, which
   stacks their RAM. Two models resident together was the direct cause of
   a hard reboot on 2026-08-14 (documented in
   [memory-and-crashes.md](../memory-and-crashes.md)): a 3.4 GB model
   left resident by its keep-alive window, plus a 6.2 GB model loading on
   top, on a 7.9 GB machine.

## Decision

- `gunicorn.conf.py` pins `workers = 1` (one process) with
  `worker_class = "gthread"` and `threads = 16`, so many HTTP/SSE
  connections are served concurrently by threads within that one process,
  while the queue and broker stay simple in-process objects with no
  cross-process synchronization needed.
- Exactly one background thread (`worker._run`, started once by
  `worker.start_worker()`) processes jobs, one at a time, off one FIFO
  `queue.Queue`. OCR runs, summary runs, and model pulls share this single
  queue — all three ultimately load a model into the same RAM budget, so
  none of them may run concurrently with any other.
- Ollama itself is configured for the same invariant from the other side:
  `OLLAMA_MAX_LOADED_MODELS=1` (`deploy/ollama-single-model.conf`), and the
  app additionally evicts any other resident model
  (`ocr_service.unload_other_models`, `keep_alive=0`) before every job, so
  the app is safe even if Ollama's own configuration is ever bypassed.
- Because a Stop cannot actually kill an in-flight Ollama request (a
  thread blocked in `recv()` does not wake when the client closes its
  socket — measured at 2 m 21 s to notice), the worker instead abandons
  the request and waits for it to drain (up to 90 s,
  `wait_for_abandoned()`) before starting the next job, so a second model
  is never loaded on top of a still-draining one.

## Consequences

- The app cannot horizontally scale within one Pi — this is by design,
  not a limitation to route around; the whole point is that concurrent
  jobs would be slower and riskier than serial ones on this hardware.
- Pause/resume of the queue is a `threading.Event` for immediate effect
  within the running process, backed by a `queue_paused` setting row so a
  restart does not silently un-pause the box
  (`worker._restore_paused_state()`).
- If the app is ever deployed on hardware with real spare RAM/GPU
  headroom, this ADR is exactly the decision to revisit — everything here
  follows from this Pi's RAM ceiling, not from anything intrinsic to the
  domain.
