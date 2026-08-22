// Document detail page: SSE live view driving progress bar, thumbnail
// grid, streaming text pane, log feed, and final results.
(function () {
  "use strict";

  const data = document.getElementById("doc-data").dataset;
  // Per-id URLs are built from the document URL rather than substituted
  // into a template: a placeholder id can collide with a real one.
  const docUrl = data.docUrl.replace(/\/$/, "");
  const pageUrl = (n) => `${docUrl}/page/${n}.png`;
  const thumbUrl = (n) => `${docUrl}/thumb/${n}.png`;
  const textUrl = (n) => `${docUrl}/page/${n}/text`;
  const summaryMdUrl = (id) => `${docUrl}/summary/${id}.md`;
  const summaryStopUrl = (id) => `${docUrl}/summary/${id}/stop`;
  const summaryDeleteUrl = (id) => `${docUrl}/summary/${id}/delete`;

  const badge = document.getElementById("doc-badge");
  const fill = document.getElementById("progress-fill");
  const caption = document.getElementById("progress-caption");
  const errorBox = document.getElementById("error-box");
  const thumbGrid = document.getElementById("thumb-grid");
  const streamPane = document.getElementById("stream-pane");
  const streamTitle = document.getElementById("stream-title");
  const caret = document.getElementById("caret");
  const logPane = document.getElementById("log-pane");
  const resultsPanel = document.getElementById("results-panel");
  const pageTexts = document.getElementById("page-texts");

  let pageCount = parseInt(data.pageCount, 10) || 0;
  let status = data.status;
  let queuePaused = !!data.queuePaused;
  // Last queue_ahead value learned from either the server-rendered page
  // or a live snapshot — the queue_state handler has no fresher number
  // of its own, so it reuses this instead of the stale server-render
  // value it used to re-parse from `data` every time (finding 10).
  let queueAheadLast = parseInt(data.queueAhead, 10) || 0;
  const pausedBanner = document.getElementById("doc-paused-banner");
  const pageState = new Map(); // page_no -> status

  function queuedCaption(n) {
    const base = n > 0
      ? `Queued — ${n} job${n > 1 ? "s" : ""} ahead of this one. ` +
        "Processing runs one job at a time."
      : "Queued — starting shortly…";
    return queuePaused ? base + " Queue paused." : base;
  }

  // Shown whenever the queue is paused *and* this document has anything
  // that would otherwise be moving — its own OCR run, or a summary
  // (finding 9: summaries never touch documents.status, so the OCR
  // status check alone would miss a paused summary-only case).
  function updatePausedBanner() {
    const active = status === "queued" || status === "rendering"
      || status === "ocr" || anySummaryActive();
    pausedBanner.classList.toggle("hidden", !(queuePaused && active));
  }

  // ---------- helpers ----------
  function setStatus(next, error) {
    status = next;
    badge.textContent = next;
    badge.className = "badge badge-" + next;
    const terminal = next === "done" || next === "error";
    document.getElementById("download-btn").classList.toggle("hidden", next !== "done");
    document.getElementById("retry-form").classList.toggle("hidden", !terminal);
    document.getElementById("stop-btn").classList.toggle("hidden", terminal);
    errorBox.classList.toggle("hidden", !error);
    if (error) errorBox.textContent = error;
    updatePhases();
    updatePausedBanner();
  }

  // Retry can switch model; populate the picker once.
  fetch(data.modelsUrl)
    .then((r) => r.json())
    .then(({ models }) => {
      const sel = document.getElementById("retry-model");
      for (const m of models) {
        const opt = document.createElement("option");
        opt.value = m.id;
        opt.textContent = m.id;
        sel.appendChild(opt);
      }
    })
    .catch(() => {});

  function updatePhases(phase) {
    const order = ["upload", "render", "ocr", "done"];
    let activeIdx =
      status === "done" ? 4 :
      status === "ocr" ? 2 :
      status === "rendering" ? 1 :
      status === "error" ? (phase === "ocr" ? 2 : 1) : 0.5;
    document.querySelectorAll(".phase").forEach((el) => {
      const idx = order.indexOf(el.dataset.phase);
      el.classList.toggle("done", idx < activeIdx || status === "done");
      el.classList.toggle("active", idx === Math.floor(activeIdx) && status !== "done" && status !== "error");
    });
  }

  function setProgress(phase, current, total) {
    // Render = first 20%, OCR = remaining 80% (single images skip render).
    let frac = 0;
    if (phase === "render") frac = 0.2 * (current / total);
    else if (phase === "ocr") frac = 0.2 + 0.8 * ((current - 1) / total);
    fill.style.width = Math.round(frac * 100) + "%";
    const label = phase === "render" ? "Rendering page" : "Recognizing page";
    caption.textContent = `${label} ${current} of ${total}…` +
      (phase === "ocr" ? etaText(current, total) : "");
    const lbl = document.getElementById(
      phase === "render" ? "phase-render-label" : "phase-ocr-label");
    if (lbl) lbl.textContent = (phase === "render" ? "Render " : "OCR ") + current + "/" + total;
    updatePhases(phase);
  }

  function ensureGrid(total) {
    if (!total || thumbGrid.children.length >= total) return;
    pageCount = total;
    for (let n = thumbGrid.children.length + 1; n <= total; n++) {
      const cell = document.createElement("div");
      cell.className = "thumb-cell placeholder";
      cell.dataset.page = n;
      cell.innerHTML =
        `<img alt="Page ${n}" loading="lazy"><span class="thumb-num">${n}</span><span class="thumb-state"></span>`;
      cell.addEventListener("click", () => {
        window.PageViewer.open(n, {
          pageUrl: pageUrl, textUrl: textUrl, total: pageCount,
        });
      });
      thumbGrid.appendChild(cell);
    }
  }

  function setThumb(n) {
    const cell = thumbGrid.querySelector(`[data-page="${n}"]`);
    if (!cell) return;
    const img = cell.querySelector("img");
    if (!img.src) {
      img.src = thumbUrl(n) + "?t=" + Date.now();
      img.onload = () => {
        img.classList.add("loaded");
        cell.classList.remove("placeholder");
      };
    }
  }

  function setPageState(n, st) {
    pageState.set(n, st);
    const cell = thumbGrid.querySelector(`[data-page="${n}"]`);
    if (!cell) return;
    cell.className = cell.className.replace(/state-\w+/g, "").trim() + " state-" + st;
  }

  function addLog(msg, raw) {
    const line = document.createElement("div");
    if (!raw) {
      const t = new Date().toLocaleTimeString();
      line.innerHTML = `<span class="log-time">${t}</span>`;
    }
    line.appendChild(document.createTextNode(msg));
    logPane.appendChild(line);
    while (logPane.children.length > 200) logPane.removeChild(logPane.firstChild);
    logPane.scrollTop = logPane.scrollHeight;
  }

  function removeHint() {
    const hint = document.getElementById("stream-hint");
    if (hint) hint.remove();
  }

  // Rolling per-page OCR duration → rough time-remaining estimate.
  let lastPageDone = null;
  let avgPageMs = null;
  function samplePageDone() {
    const now = Date.now();
    if (lastPageDone !== null) {
      const sample = now - lastPageDone;
      avgPageMs = avgPageMs === null ? sample : avgPageMs * 0.6 + sample * 0.4;
    }
    lastPageDone = now;
  }
  function etaText(current, total) {
    if (avgPageMs === null) return "";
    const ms = (total - current + 1) * avgPageMs;
    const min = Math.round(ms / 60000);
    if (min < 1) return " · under a minute left";
    if (min < 60) return ` · ~${min} min left`;
    return ` · ~${Math.floor(min / 60)}h ${min % 60}m left`;
  }

  // Streaming text: batch deltas per animation frame so the DOM isn't
  // hammered by every token. Reasoning models interleave dim "thinking"
  // text ahead of the real answer.
  let pendingItems = [];
  let flushScheduled = false;
  let thinkSpan = null;
  function appendStream(text, isThinking) {
    removeHint();
    pendingItems.push([isThinking ? 1 : 0, text]);
    if (flushScheduled) return;
    flushScheduled = true;
    requestAnimationFrame(() => {
      flushScheduled = false;
      for (const [kind, chunk] of pendingItems) {
        if (kind === 1) {
          if (!thinkSpan) {
            thinkSpan = document.createElement("span");
            thinkSpan.className = "think";
            streamPane.insertBefore(thinkSpan, caret);
          }
          thinkSpan.appendChild(document.createTextNode(chunk));
        } else {
          thinkSpan = null;
          streamPane.insertBefore(document.createTextNode(chunk), caret);
        }
      }
      pendingItems = [];
      const nearBottom =
        streamPane.scrollHeight - streamPane.scrollTop - streamPane.clientHeight < 80;
      if (nearBottom) streamPane.scrollTop = streamPane.scrollHeight;
    });
  }

  function clearStream(title) {
    streamTitle.textContent = title;
    while (streamPane.firstChild !== caret) streamPane.removeChild(streamPane.firstChild);
    pendingItems = [];
    thinkSpan = null;
  }

  function addPageText(n, st, text) {
    let block = pageTexts.querySelector(`[data-page="${n}"]`);
    if (!block) {
      block = document.createElement("div");
      block.className = "page-text-block";
      block.dataset.page = n;
      pageTexts.appendChild(block);
    }
    block.innerHTML = `<h4>Page ${n}</h4>`;
    if (text) {
      const pre = document.createElement("pre");
      pre.textContent = text;
      block.appendChild(pre);
    } else {
      block.insertAdjacentHTML("beforeend",
        `<p class="page-text-empty">${st === "empty" ? "(blank page)" : "(no text)"}</p>`);
    }
    resultsPanel.classList.remove("hidden");
  }

  // A 248-page document would otherwise fire 248 fetches at once and
  // starve the SSE stream on this Pi; keep a few in flight instead.
  const TEXT_FETCH_CONCURRENCY = 4;
  const textQueue = [];
  let textInFlight = 0;

  function pumpTextQueue() {
    while (textInFlight < TEXT_FETCH_CONCURRENCY && textQueue.length) {
      const n = textQueue.shift();
      textInFlight++;
      fetch(textUrl(n))
        .then((r) => r.json())
        .then((d) => {
          if (d.status === "done" || d.status === "empty")
            addPageText(n, d.status, d.text);
        })
        .catch(() => {})
        .finally(() => { textInFlight--; pumpTextQueue(); });
    }
  }

  function queuePageText(n) {
    textQueue.push(n);
    pumpTextQueue();
  }

  function loadAllTexts() {
    for (let n = 1; n <= pageCount; n++) queuePageText(n);
  }

  // ---------- summaries ----------
  // One entry per run: the DB row plus whatever is streaming into it now.
  const summaries = new Map(); // id -> {row, text, thinking, started}
  let activeSummary = null;
  const tabsEl = document.getElementById("summary-tabs");
  const bodyEl = document.getElementById("summary-body");
  const emptyEl = document.getElementById("summary-empty");
  const summaryErr = document.getElementById("summary-error");
  const modelSel = document.getElementById("summary-model");
  const presetSel = document.getElementById("summary-preset");
  const instructionEl = document.getElementById("summary-instruction");
  const summarizeBtn = document.getElementById("summarize-btn");

  function esc(s) {
    return s.replace(/[&<>"]/g, (c) =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
  }

  // Minimal Markdown → HTML: headings, bold/italic/code, lists and pipe
  // tables cover everything the summary presets ask models to produce.
  function md(src) {
    const lines = esc(src).split("\n");
    const out = [];
    let list = null;
    const inline = (t) => t
      .replace(/`([^`]+)`/g, "<code>$1</code>")
      .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
      .replace(/(^|[\s(])\*([^*\n]+)\*/g, "$1<em>$2</em>");
    const closeList = () => { if (list) { out.push(`</${list}>`); list = null; } };
    for (let i = 0; i < lines.length; i++) {
      const line = lines[i];
      const isRow = /^\s*\|.*\|\s*$/.test(line);
      const isSep = /^\s*\|?[\s:|-]+\|[\s:|-]*$/.test(lines[i + 1] || "");
      if (isRow && isSep) {
        closeList();
        const cells = (row) => row.trim().replace(/^\||\|$/g, "").split("|");
        out.push("<table><thead><tr>" +
          cells(line).map((c) => `<th>${inline(c.trim())}</th>`).join("") +
          "</tr></thead><tbody>");
        i++;
        while (i + 1 < lines.length && /^\s*\|.*\|\s*$/.test(lines[i + 1])) {
          i++;
          out.push("<tr>" + cells(lines[i])
            .map((c) => `<td>${inline(c.trim())}</td>`).join("") + "</tr>");
        }
        out.push("</tbody></table>");
        continue;
      }
      const heading = line.match(/^(#{1,6})\s+(.*)$/);
      if (heading) {
        closeList();
        const level = Math.min(heading[1].length + 2, 6);
        out.push(`<h${level}>${inline(heading[2])}</h${level}>`);
        continue;
      }
      const bullet = line.match(/^\s*[-*+]\s+(.*)$/);
      const numbered = line.match(/^\s*\d+[.)]\s+(.*)$/);
      if (bullet || numbered) {
        const want = bullet ? "ul" : "ol";
        if (list !== want) { closeList(); list = want; out.push(`<${want}>`); }
        out.push(`<li>${inline((bullet || numbered)[1])}</li>`);
        continue;
      }
      if (!line.trim()) { closeList(); continue; }
      closeList();
      out.push(`<p>${inline(line)}</p>`);
    }
    closeList();
    return out.join("");
  }

  function fmtDuration(ms) {
    if (!ms && ms !== 0) return null;
    if (ms < 1000) return ms + " ms";
    if (ms < 60000) return (ms / 1000).toFixed(1) + " s";
    const s = Math.round(ms / 1000);
    return `${Math.floor(s / 60)} min ${s % 60} s`;
  }

  function statsChips(row) {
    const chips = [];
    const dur = fmtDuration(row.total_ms);
    if (dur) chips.push("⏱ " + dur);
    if (row.prompt_tokens || row.eval_tokens)
      chips.push(`${row.prompt_tokens || 0} in / ${row.eval_tokens || 0} out tokens`);
    if (row.eval_tokens && row.eval_ms)
      chips.push((row.eval_tokens / (row.eval_ms / 1000)).toFixed(1) + " tok/s");
    if (row.load_ms) chips.push("load " + fmtDuration(row.load_ms));
    if (row.source_pages)
      chips.push(`page ${row.source_pages} · ${row.source_chars || 0} chars`);
    if (row.preset_label) chips.push(row.preset_label);
    return chips;
  }

  function tabLabel(row) {
    const t = (row.created_at || "").slice(11, 16);
    return `${row.model}${t ? " · " + t : ""}`;
  }

  function renderTabs() {
    const entries = [...summaries.values()]
      .sort((a, b) => b.row.id - a.row.id);
    tabsEl.classList.toggle("hidden", entries.length === 0);
    emptyEl.classList.toggle("hidden", entries.length > 0);
    tabsEl.innerHTML = "";
    for (const entry of entries) {
      const tab = document.createElement("button");
      tab.type = "button";
      tab.className = "summary-tab state-" + entry.row.status +
        (entry.row.id === activeSummary ? " active" : "");
      tab.innerHTML = `<span class="tab-dot"></span>${esc(tabLabel(entry.row))}`;
      tab.addEventListener("click", () => {
        activeSummary = entry.row.id;
        renderTabs();
        renderBody();
      });
      tabsEl.appendChild(tab);
    }
  }

  let tickTimer = null;
  function renderBody() {
    if (tickTimer) { clearInterval(tickTimer); tickTimer = null; }
    const entry = summaries.get(activeSummary);
    if (!entry) { bodyEl.innerHTML = ""; bodyEl.appendChild(emptyEl); return; }
    const row = entry.row;
    const running = row.status === "queued" || row.status === "running";

    const wrap = document.createElement("div");
    wrap.className = "summary-view";

    const meta = document.createElement("div");
    meta.className = "summary-meta";
    meta.innerHTML =
      `<span class="summary-model">${esc(row.model)}</span>` +
      `<span class="summary-when">${esc(row.preset_label || row.preset)}` +
      (row.instruction ? ` · “${esc(row.instruction)}”` : "") + `</span>`;
    const actions = document.createElement("span");
    actions.className = "summary-actions";
    if (running) {
      const elapsed = document.createElement("span");
      elapsed.className = "summary-elapsed";
      const tick = () => {
        const secs = Math.round((Date.now() - entry.started) / 1000);
        elapsed.textContent = row.status === "queued"
          ? "queued…" : `${secs}s`;
      };
      tick();
      tickTimer = setInterval(tick, 1000);
      actions.appendChild(elapsed);
      actions.appendChild(actionBtn("■ Stop", "btn-danger-ghost", () =>
        post(summaryStopUrl(row.id))));
    } else if (row.status === "done") {
      const dl = document.createElement("a");
      dl.className = "btn btn-ghost";
      dl.href = summaryMdUrl(row.id);
      dl.textContent = "⬇ Markdown";
      actions.appendChild(dl);
    }
    actions.appendChild(actionBtn("🗑", "btn-danger-ghost", () => {
      if (!confirm("Delete this summary?")) return;
      post(summaryDeleteUrl(row.id)).then(() => {
        summaries.delete(row.id);
        const rest = [...summaries.keys()].sort((a, b) => b - a);
        activeSummary = rest.length ? rest[0] : null;
        renderTabs();
        renderBody();
      });
    }));
    meta.appendChild(actions);
    wrap.appendChild(meta);

    if (row.status === "error") {
      const box = document.createElement("div");
      box.className = "error-box";
      box.textContent = row.error || "Failed.";
      wrap.appendChild(box);
    }

    const thinking = running ? entry.thinking : row.thinking;
    if (thinking) {
      const det = document.createElement("details");
      det.className = "summary-thinking";
      det.open = running;
      det.innerHTML = `<summary>Model thinking</summary><div class="think"></div>`;
      det.querySelector(".think").textContent = thinking;
      wrap.appendChild(det);
    }

    const text = running ? entry.text : (row.text || "");
    const body = document.createElement("div");
    body.className = "summary-text" + (running ? " streaming" : "");
    if (text) body.innerHTML = md(text);
    else if (running) body.innerHTML =
      `<span class="stream-hint">${row.status === "queued"
        ? "Queued — waiting for the worker…"
        : "Loading the model and reading the pages…"}</span>`;
    if (running) body.insertAdjacentHTML("beforeend", '<span class="caret"></span>');
    wrap.appendChild(body);

    if (row.status === "done") {
      const chips = document.createElement("div");
      chips.className = "summary-stats";
      for (const chip of statsChips(row)) {
        const el = document.createElement("span");
        el.className = "chip";
        el.textContent = chip;
        chips.appendChild(el);
      }
      wrap.appendChild(chips);
    }

    bodyEl.innerHTML = "";
    bodyEl.appendChild(wrap);
  }

  function actionBtn(label, cls, onClick) {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "btn " + cls;
    b.textContent = label;
    b.addEventListener("click", onClick);
    return b;
  }

  function post(url, payload) {
    return fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json", Accept: "application/json" },
      body: JSON.stringify(payload || {}),
    }).then(async (r) => {
      const body = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(body.error || `Request failed (${r.status})`);
      return body;
    });
  }

  function upsertSummary(row, live) {
    const existing = summaries.get(row.id);
    const entry = existing || { text: "", thinking: "", started: Date.now() };
    entry.row = row;
    if (live) {
      entry.text = live.text || entry.text;
      entry.thinking = live.thinking || entry.thinking;
    }
    if (row.status === "done" || row.status === "error") {
      entry.text = row.text || entry.text;
      entry.thinking = row.thinking || entry.thinking;
    }
    summaries.set(row.id, entry);
    return entry;
  }

  function anySummaryActive() {
    for (const e of summaries.values())
      if (e.row.status === "queued" || e.row.status === "running") return true;
    return false;
  }

  function loadSummaries() {
    return fetch(data.summariesUrl)
      .then((r) => r.json())
      .then(({ summaries: rows }) => {
        for (const row of rows) upsertSummary(row, row.live);
        if (activeSummary === null && rows.length) activeSummary = rows[0].id;
        renderTabs();
        renderBody();
        return rows;
      })
      .catch(() => []);
  }

  fetch(data.textModelsUrl)
    .then((r) => r.json())
    .then(({ models }) => {
      modelSel.innerHTML = "";
      if (!models.length) {
        modelSel.innerHTML = '<option value="">no text models installed</option>';
        summarizeBtn.disabled = true;
        return;
      }
      for (const m of models) {
        const opt = document.createElement("option");
        opt.value = m.id;
        opt.textContent = m.label || m.id;
        if (m.default) opt.selected = true;
        modelSel.appendChild(opt);
      }
    })
    .catch(() => {});

  summarizeBtn.addEventListener("click", () => {
    summaryErr.classList.add("hidden");
    const model = modelSel.value;
    if (!model) {
      summaryErr.textContent = "No model selected.";
      summaryErr.classList.remove("hidden");
      return;
    }
    summarizeBtn.disabled = true;
    post(data.summarizeUrl, {
      model,
      preset: presetSel.value,
      instruction: instructionEl.value.trim(),
    })
      .then(({ summary }) => {
        upsertSummary(summary);
        activeSummary = summary.id;
        renderTabs();
        renderBody();
        ensureConnected();
      })
      .catch((err) => {
        summaryErr.textContent = err.message;
        summaryErr.classList.remove("hidden");
      })
      .finally(() => { summarizeBtn.disabled = false; });
  });

  // Streamed deltas land on the entry, and repaint only if it's on screen.
  // Re-rendering Markdown on every token is quadratic in the summary
  // length; coalesce into one repaint per frame like the OCR stream does.
  let summaryFlush = false;
  function summaryDelta(id, field, text) {
    const entry = summaries.get(id);
    if (!entry) return;
    entry[field] += text;
    if (id !== activeSummary || summaryFlush) return;
    summaryFlush = true;
    requestAnimationFrame(() => {
      summaryFlush = false;
      paintSummary(entry, field);
    });
  }

  function paintSummary(entry, field) {
    if (field === "thinking") {
      const el = bodyEl.querySelector(".summary-thinking .think");
      if (el) { el.textContent = entry.thinking; return; }
    } else {
      const el = bodyEl.querySelector(".summary-text");
      if (el) {
        const caret = el.querySelector(".caret");
        el.innerHTML = md(entry.text);
        if (caret) el.appendChild(caret);
        return;
      }
    }
    renderBody();
  }

  // ---------- snapshot / SSE ----------
  function applySnapshot(s) {
    // queuePaused/queueAheadLast come from every snapshot, not only while
    // this document is itself 'queued' — a summary can be queued/running
    // against an otherwise-finished document, and the paused banner needs
    // the current flag regardless (finding 10).
    if (typeof s.queue_paused === "boolean") queuePaused = s.queue_paused;
    if (typeof s.queue_ahead === "number") queueAheadLast = s.queue_ahead;
    if (s.summaries) {
      for (const row of s.summaries) upsertSummary(row, row.live);
      if (activeSummary === null && s.summaries.length)
        activeSummary = s.summaries[0].id;
      renderTabs();
      renderBody();
    }
    setStatus(s.doc.status, s.doc.error);
    ensureGrid(s.doc.page_count || s.pages.length);
    if (s.log_tail && s.log_tail.length && !logPane.children.length) {
      for (const line of s.log_tail) addLog(line, true);
    }
    for (const p of s.pages) {
      if (p.status !== "pending") setThumb(p.page_no);
      setPageState(p.page_no, p.status);
      if (p.has_text) queuePageText(p.page_no);
    }
    if (s.live) {
      if (s.live.phase) setProgress(s.live.phase, s.live.current, s.live.total);
      if (s.live.partial_page) {
        clearStream(`Live text — page ${s.live.partial_page}`);
        if (s.live.partial_thinking) appendStream(s.live.partial_thinking, true);
        if (s.live.partial_text) appendStream(s.live.partial_text);
        setPageState(s.live.partial_page, "ocr");
      }
    }
    if (s.doc.status === "done") {
      fill.style.width = "100%";
      caption.textContent = "Complete — " + (s.doc.page_count || 0) + " pages.";
      caret.style.display = "none";
    } else if (s.doc.status === "error") {
      caption.textContent = "Failed.";
      caret.style.display = "none";
    } else if (s.doc.status === "queued") {
      caption.textContent = queuedCaption(queueAheadLast);
    }
    updatePausedBanner();
  }

  let source = null;
  function closeSource() {
    if (source) { source.close(); source = null; }
  }
  function ensureConnected() {
    if (!source) connect();
  }
  // The server ends the stream once the document is terminal and no
  // summary is left running; close on our side too, or EventSource would
  // reconnect forever.
  function maybeDisconnect() {
    if ((status === "done" || status === "error") && !anySummaryActive())
      closeSource();
  }

  function connect() {
    const es = new EventSource(data.eventsUrl);
    source = es;
    es.addEventListener("snapshot", (e) => {
      applySnapshot(JSON.parse(e.data));
      maybeDisconnect();
    });
    es.addEventListener("summary_status", (e) => {
      const d = JSON.parse(e.data);
      const entry = summaries.get(d.id);
      if (!entry) { loadSummaries(); return; }
      entry.row = Object.assign({}, entry.row, d, { id: d.id });
      if (d.status === "running") entry.started = Date.now();
      renderTabs();
      if (d.id === activeSummary) renderBody();
    });
    es.addEventListener("summary_thinking", (e) => {
      const d = JSON.parse(e.data);
      summaryDelta(d.id, "thinking", d.text);
    });
    es.addEventListener("summary_chunk", (e) => {
      const d = JSON.parse(e.data);
      summaryDelta(d.id, "text", d.text);
    });
    es.addEventListener("summary_done", (e) => {
      const d = JSON.parse(e.data);
      upsertSummary(d.summary);
      renderTabs();
      if (d.id === activeSummary) renderBody();
      maybeDisconnect();
    });
    es.addEventListener("summary_error", (e) => {
      const d = JSON.parse(e.data);
      const entry = summaries.get(d.id);
      if (entry) {
        entry.row = Object.assign({}, entry.row,
          { status: "error", error: d.message });
        renderTabs();
        if (d.id === activeSummary) renderBody();
      }
      maybeDisconnect();
    });
    es.addEventListener("status", (e) => setStatus(JSON.parse(e.data).status));
    es.addEventListener("queue_state", (e) => {
      queuePaused = JSON.parse(e.data).paused;
      if (status === "queued") caption.textContent = queuedCaption(queueAheadLast);
      updatePausedBanner();
    });
    es.addEventListener("log", (e) => addLog(JSON.parse(e.data).msg));
    es.addEventListener("page_count", (e) => ensureGrid(JSON.parse(e.data).total));
    es.addEventListener("progress", (e) => {
      const d = JSON.parse(e.data);
      setProgress(d.phase, d.current, d.total);
      if (d.phase === "ocr") {
        clearStream(`Live text — page ${d.current}`);
        setPageState(d.current, "ocr");
      }
    });
    es.addEventListener("page_rendered", (e) => {
      const d = JSON.parse(e.data);
      ensureGrid(d.total);
      setThumb(d.page);
      setPageState(d.page, "rendered");
    });
    es.addEventListener("stream_chunk", (e) => appendStream(JSON.parse(e.data).text));
    es.addEventListener("thinking_chunk", (e) => appendStream(JSON.parse(e.data).text, true));
    es.addEventListener("page_done", (e) => {
      const d = JSON.parse(e.data);
      samplePageDone();
      setPageState(d.page, d.status);
      addPageText(d.page, d.status, d.text);
    });
    es.addEventListener("deleted", () => {
      closeSource();
      window.location.href = document.body.dataset.root;
    });
    es.addEventListener("done", (e) => {
      const d = JSON.parse(e.data);
      setStatus("done");
      fill.style.width = "100%";
      caption.textContent = "Complete — " + d.page_count + " pages.";
      caret.style.display = "none";
      // The server keeps the stream open while a summary is still running.
      maybeDisconnect();
    });
    es.addEventListener("error", (e) => {
      if (e.data) {
        setStatus("error", JSON.parse(e.data).message);
        caret.style.display = "none";
        maybeDisconnect();
      }
      // Without data it's a transport error: EventSource auto-reconnects
      // and the next snapshot restores state.
    });
  }

  // Initial paint from server-rendered data, then go live.
  setStatus(status, data.error || null);
  ensureGrid(pageCount);
  if (status === "queued") {
    caption.textContent = queuedCaption(queueAheadLast);
  }
  if (status === "done" || status === "error") {
    for (let n = 1; n <= pageCount; n++) setThumb(n);
    caret.style.display = "none";
    if (status === "done") {
      fill.style.width = "100%";
      caption.textContent = "Complete — " + pageCount + " pages.";
      loadAllTexts();
    } else {
      caption.textContent = "Failed.";
    }
    // A finished document may still have a summary running (e.g. after a
    // reload): fetch the list first, then go live only if one is — and
    // recheck the paused banner, since anySummaryActive() was empty the
    // first time setStatus() ran, above.
    loadSummaries().then(() => {
      updatePausedBanner();
      if (anySummaryActive()) ensureConnected();
    });
  } else {
    connect();
  }
})();
