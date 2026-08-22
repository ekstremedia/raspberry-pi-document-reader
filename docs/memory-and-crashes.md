# RAM, models, and the crash of 2026-08-14

This Pi 5 has **7.9 GB of RAM and 2 GB of zram** (compressed swap, which itself
lives in RAM — it buys very little under real pressure). Every local model has
to fit in that, next to gunicorn, Apache, and the desktop.

On 2026-08-14 the Pi hard-rebooted while summaries were being tested. This
documents what happened, why, what was changed to prevent it, and the numbers
you need to keep the demo inside the memory budget.

## TL;DR

Ollama keeps a model loaded for **five minutes after the last request** and, on
a CPU-only host, is willing to hold **three at once**. Comparing a small model
with a large one therefore stacks them in RAM. Two models were resident at the
same time — roughly **9.6 GB asked of a 7.9 GB machine** — and the kernel took
the box down.

The app now evicts every other resident model before each Ollama job, and waits
for a stopped request to drain before loading the next model.

## What happened

| Local time | Event |
|---|---|
| 15:42:14 | A `llama3.2:3b` summary finishes. Ollama keeps it resident — **3.4 GB**, for five minutes. |
| ~15:44 | A `llama3.1:8b` summary starts. Ollama begins loading **6.2 GB** on top. |
| ~15:44:40 | Stop is pressed. The app abandons the HTTP request (by design), but **Ollama keeps loading and generating** until it notices the dead connection. |
| ~15:45 | 3.4 GB + 6.2 GB ≈ 9.6 GB demanded of 7.9 GB. Kernel OOM, hard reboot. |

Both failure modes fired at once: an idle model still held in RAM, and an
abandoned request that kept working after Stop.

## Evidence

There is no direct proof in the logs, because journald was running with
`Storage=auto` and no `/var/log/journal` directory — nothing survived the
reboot, and `journalctl -b -1` reports *"no persistent journal was found"*.
That has since been fixed (see [Hardening](#hardening)).

The circumstantial case is strong, and the numbers were measured afterwards on
this exact machine:

- Resident cost is **far higher than the file size** — a 4.9 GB model needs
  6.2 GB resident at `num_ctx 8192`, because the KV cache is charged on top.
- `llama3.1:8b` running **alone** peaked at `used=7129M, available=932M`. There
  was no room for a second model of any size, let alone a 3.4 GB one.
- Power was ruled out: `vcgencmd get_throttled` returned `0x0` and the SoC was
  at 50 °C, so this was not the classic Pi 5 undervoltage brownout.

## Measured model costs

All at `num_ctx 8192`, which is what this app uses. "Summary" is a 3-page
document profile (~900 prompt tokens), measured end to end including load.

| Model | On disk | **Resident** | Load | Summary | tok/s |
|---|---|---|---|---|---|
| `glm-ocr:q8_0` | 1.6 GB | 1.9 GB | ~19 s | OCR only (~2–3 min/page) | — |
| `qwen3:1.7b` | 1.4 GB | 2.4 GB | 46 s | 399 s (726 tokens, mostly thinking) | 2.4 |
| `llama3.2:3b` | 2.0 GB | 3.4 GB | 27 s | **83 s** | 4.1 |
| `gemma3:4b` | 3.3 GB | 3.6 GB | 43 s | 110 s | 3.4 |
| `qwen3.5:4b` | 3.4 GB | 3.9 GB | 44 s | — | — |
| `llama3.1:8b` | 4.9 GB | **6.2 GB** | 61 s | 223 s | 1.8 |

Rules of thumb for the demo:

- **`llama3.2:3b` is the sweet spot** — fastest summaries and modest RAM.
- **`llama3.1:8b` is the "watch it struggle" exhibit.** It runs, but leaves
  under 1 GB free; don't browse the app *on* the Pi while it does.
- Two models must never be resident together. Anything above ~3.5 GB resident
  plus anything else is over budget.

## What the app does about it

Both fixes live in `ocr_service.py` and are used by the OCR and summary paths
alike.

**1. Evict before loading** — `unload_other_models(client, keep, emit)` is
called at the start of every Ollama job. It reads `client.ps()` and issues a
`generate(..., keep_alive=0)` against every other resident model, which unloads
it immediately. The eviction is logged per document:

```text
[2026-08-14 15:54:23] Summary #5 [gemma3:4b]: Unloading llama3.2:3b to free memory...
```

This makes the app safe regardless of how Ollama itself is configured.

**2. Drain abandoned requests** — Stop cannot kill an in-flight Ollama call:
the request runs in a helper thread, and a thread already blocked in `recv()`
does not wake when the socket is closed (measured: 2 m 21 s to notice). So Stop
*abandons* the request instead, which is instant (~100 ms) but leaves Ollama
working in the background. `call_interruptible()` now records those abandoned
threads, and `worker._run()` calls `wait_for_abandoned()` before each job —
blocking up to 90 s so the next model is never loaded on top of a dying one.

## Hardening

**Done — persistent logs.** So the next crash leaves evidence:

```bash
sudo mkdir -p /var/log/journal
sudo systemd-tmpfiles --create --prefix /var/log/journal
sudo systemctl restart systemd-journald
```

Verify with `journalctl --disk-usage`; after a crash, read the previous boot
with `journalctl -b -1 -p err` and look for `Out of memory: Killed process`.

**Done — one model at a time at the Ollama level**, belt-and-braces alongside
the app's own eviction. `deploy/install.sh` applies this automatically; to do
it by hand:

```bash
sudo install -Dm644 deploy/ollama-single-model.conf \
  /etc/systemd/system/ollama.service.d/single-model.conf
sudo systemctl daemon-reload && sudo systemctl restart ollama
```

Verify with `systemctl show ollama -p Environment` — it should list
`OLLAMA_MAX_LOADED_MODELS=1`.

## Diagnosing next time

```bash
free -m                  # used / available right now
ollama ps                # which models are resident, their size, and expiry
vcgencmd get_throttled   # 0x0 = clean; bit 0 = undervoltage now, bit 16 = has occurred
vcgencmd measure_temp
journalctl -b -1 -p err  # errors from the boot before this one
grep -i "out of memory" /var/log/kern.log 2>/dev/null
```

`ollama ps` is the one to watch during a demo: if it ever lists two models,
something has bypassed the eviction path.
