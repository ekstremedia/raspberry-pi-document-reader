// Document detail page: SSE live view driving progress bar, thumbnail
// grid, streaming text pane, log feed, and final results.
(function () {
  "use strict";

  const data = document.getElementById("doc-data").dataset;
  const pageUrlT = data.pageUrl;
  const thumbUrlT = data.thumbUrl;
  const textUrlT = data.textUrl;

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
  const pageState = new Map(); // page_no -> status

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
          pageUrl: pageUrlT, textUrl: textUrlT, total: pageCount,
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
      img.src = thumbUrlT.replace("9999", String(n)) + "?t=" + Date.now();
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

  function loadAllTexts() {
    for (let n = 1; n <= pageCount; n++) {
      fetch(textUrlT.replace("9999", String(n)))
        .then((r) => r.json())
        .then((d) => { if (d.status === "done" || d.status === "empty") addPageText(n, d.status, d.text); })
        .catch(() => {});
    }
  }

  // ---------- snapshot / SSE ----------
  function applySnapshot(s) {
    setStatus(s.doc.status, s.doc.error);
    ensureGrid(s.doc.page_count || s.pages.length);
    if (s.log_tail && s.log_tail.length && !logPane.children.length) {
      for (const line of s.log_tail) addLog(line, true);
    }
    for (const p of s.pages) {
      if (p.status !== "pending") setThumb(p.page_no);
      setPageState(p.page_no, p.status);
      if (p.has_text) {
        fetch(textUrlT.replace("9999", String(p.page_no)))
          .then((r) => r.json())
          .then((d) => addPageText(p.page_no, d.status, d.text))
          .catch(() => {});
      }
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
      const n = s.queue_ahead || 0;
      caption.textContent = n > 0
        ? `Queued — ${n} document${n > 1 ? "s" : ""} ahead of this one. ` +
          "Processing runs one document at a time."
        : "Queued — starting shortly…";
    }
  }

  function connect() {
    const es = new EventSource(data.eventsUrl);
    es.addEventListener("snapshot", (e) => applySnapshot(JSON.parse(e.data)));
    es.addEventListener("status", (e) => setStatus(JSON.parse(e.data).status));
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
      es.close();
      window.location.href = document.body.dataset.root;
    });
    es.addEventListener("done", (e) => {
      const d = JSON.parse(e.data);
      setStatus("done");
      fill.style.width = "100%";
      caption.textContent = "Complete — " + d.page_count + " pages.";
      caret.style.display = "none";
      es.close();
    });
    es.addEventListener("error", (e) => {
      if (e.data) {
        setStatus("error", JSON.parse(e.data).message);
        caret.style.display = "none";
        es.close();
      }
      // Without data it's a transport error: EventSource auto-reconnects
      // and the next snapshot restores state.
    });
  }

  // Initial paint from server-rendered data, then go live.
  setStatus(status, data.error || null);
  ensureGrid(pageCount);
  if (status === "queued") {
    const n = parseInt(data.queueAhead, 10) || 0;
    caption.textContent = n > 0
      ? `Queued — ${n} document${n > 1 ? "s" : ""} ahead of this one. ` +
        "Processing runs one document at a time."
      : "Queued — starting shortly…";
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
  } else {
    connect();
  }
})();
