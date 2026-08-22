// Document detail page: SSE live view driving progress bar, thumbnail
// grid, streaming text pane, log feed, and the four-tab layout (Details /
// Previews / Text / AI). Vanilla JS, one file, sectioned by comment
// banners below — matches the codebase's existing pattern (jobs.js).
(function () {
  "use strict";

  const data = document.getElementById("doc-data").dataset;
  // Per-id URLs are built from the document URL rather than substituted
  // into a template: a placeholder id can collide with a real one.
  const docUrl = data.docUrl.replace(/\/$/, "");
  const pageUrl = (n) => `${docUrl}/page/${n}.png`;
  const thumbUrl = (n) => `${docUrl}/thumb/${n}.png`;
  const textUrl = (n) => `${docUrl}/page/${n}/text`;
  const runsListUrl = `${docUrl}/runs`;
  const runPagesUrl = (id) => `${docUrl}/run/${id}/pages`;
  const runRatingUrl = (id) => `${docUrl}/run/${id}/rating`;
  const runNotesUrl = (id) => `${docUrl}/run/${id}/notes`;
  const runDeleteUrl = (id) => `${docUrl}/run/${id}/delete`;
  const runActivateUrl = (id) => `${docUrl}/run/${id}/activate`;
  const summaryRatingUrl = (id) => `${docUrl}/summary/${id}/rating`;
  const summaryNotesUrl = (id) => `${docUrl}/summary/${id}/notes`;
  const summaryMdUrl = (id) => `${docUrl}/summary/${id}.md`;
  const summaryStopUrl = (id) => `${docUrl}/summary/${id}/stop`;
  const summaryDeleteUrl = (id) => `${docUrl}/summary/${id}/delete`;

  const TESSERACT_MODEL_ID = "tesseract";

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
  const textEmptyHint = document.getElementById("text-empty-hint");
  const textRunIndicator = document.getElementById("text-run-indicator");
  const textMakeActiveBtn = document.getElementById("text-make-active-btn");
  const textDownloadBtn = document.getElementById("text-download-btn");

  let pageCount = parseInt(data.pageCount, 10) || 0;
  let status = data.status;
  let queuePaused = !!data.queuePaused;
  let activeRunId = data.activeRunId ? parseInt(data.activeRunId, 10) : null;
  // Last queue_ahead value learned from either the server-rendered page
  // or a live snapshot — the queue_state handler has no fresher number
  // of its own, so it reuses this instead of the stale server-render
  // value it used to re-parse from `data` every time (finding 10).
  let queueAheadLast = parseInt(data.queueAhead, 10) || 0;
  const pausedBanner = document.getElementById("doc-paused-banner");
  const pageState = new Map(); // page_no -> status
  // Declared early (not down in the "AI tab" section where they're used)
  // so updateAiActivityDot()/anySummaryActive() can be called safely from
  // showTab() during the very first, synchronous tab-bar setup below —
  // those two consts would otherwise still be in their temporal dead
  // zone at that point.
  const ocrRuns = new Map(); // id -> row from ocr_runs
  const summaries = new Map(); // id -> {row, text, thinking, started}
  let activeSummary = null;
  const selectedForCompare = []; // [{kind, id}, ...] max 2, same kind only

  function esc(s) {
    return s.replace(/[&<>"]/g, (c) =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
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

  function fmtDuration(ms) {
    if (!ms && ms !== 0) return null;
    if (ms < 1000) return ms + " ms";
    if (ms < 60000) return (ms / 1000).toFixed(1) + " s";
    const s = Math.round(ms / 1000);
    return `${Math.floor(s / 60)} min ${s % 60} s`;
  }

  // F3: run_pages' per-page stats (prompt_tokens/eval_tokens/ms), compact
  // and only the fields that are non-null — a Tesseract page carries only
  // ms, an Ollama page carries both tokens and ms.
  function pageStatsText(page) {
    if (!page) return "";
    const bits = [];
    const promptTokens = page.prompt_tokens;
    const evalTokens = page.eval_tokens;
    if (promptTokens !== null && promptTokens !== undefined ||
        evalTokens !== null && evalTokens !== undefined) {
      bits.push(`${(promptTokens || 0) + (evalTokens || 0)} tok`);
    }
    const duration = fmtDuration(page.ms);
    if (duration !== null) bits.push(duration);
    return bits.join(" · ");
  }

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

  // ================================================================
  // Tabs — active tab lives in the URL hash so links/reloads land right.
  // ================================================================
  const TAB_NAMES = ["details", "previews", "text", "ai"];
  const tabButtons = Array.from(document.querySelectorAll(".tab-btn"));
  const tabPanels = Array.from(document.querySelectorAll(".tab-panel"));
  const aiActivityDot = document.getElementById("ai-activity-dot");

  function currentTab() {
    const h = (location.hash || "").replace(/^#/, "");
    return TAB_NAMES.includes(h) ? h : "details";
  }

  function showTab(name) {
    for (const btn of tabButtons) {
      const isActive = btn.dataset.tab === name;
      btn.classList.toggle("active", isActive);
      btn.setAttribute("aria-selected", isActive ? "true" : "false");
    }
    for (const panel of tabPanels) panel.classList.toggle("active", panel.dataset.tab === name);
    // Now-focused: the AI-tab activity dot only means anything while the
    // tab is NOT the one on screen (finding 13); switching to it also
    // needs a one-off scroll-to-bottom for the stream pane, which was
    // sitting in a display:none panel (finding 8 — scrollHeight/
    // scrollTop/clientHeight are all 0 while hidden, so the pane cannot
    // keep itself scrolled to the bottom on its own while off-screen).
    updateAiActivityDot();
    if (name === "ai") {
      requestAnimationFrame(() => { streamPane.scrollTop = streamPane.scrollHeight; });
    }
  }

  window.addEventListener("hashchange", () => showTab(currentTab()));
  showTab(currentTab());

  function updateAiActivityDot() {
    const active = (status === "queued" || status === "rendering"
      || status === "ocr" || anySummaryActive()) && currentTab() !== "ai";
    aiActivityDot.classList.toggle("hidden", !active);
  }

  // ---------- helpers ----------
  function setStatus(next, error) {
    status = next;
    badge.textContent = next;
    badge.className = "badge badge-" + next;
    const terminal = next === "done" || next === "error";
    document.getElementById("download-btn").classList.toggle("hidden", next !== "done");
    document.getElementById("stop-btn").classList.toggle("hidden", terminal);
    errorBox.classList.toggle("hidden", !error);
    if (error) errorBox.textContent = error;
    updatePhases();
    updatePausedBanner();
    updateAiActivityDot();
    updateTextTabButtons();
  }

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

  // ================================================================
  // Previews tab — thumbnail grid (also feeds the Details-tab page-1 shot)
  // ================================================================
  const detailsThumbLink = document.getElementById("details-thumb-link");
  const detailsThumbImg = document.getElementById("details-thumb-img");
  // Registered once here (not inside setThumb, which can run many times
  // as pages/reload events land) — a listener added with {once:true}
  // inside setThumb only ever fires on the *first* call, and repeated
  // calls without {once:true} would stack duplicate listeners instead.
  detailsThumbLink.addEventListener("click", (e) => {
    e.preventDefault();
    location.hash = "previews";
    window.PageViewer.open(1, { pageUrl: pageUrl, textUrl: textUrl, total: pageCount });
  });

  function ensureGrid(total) {
    if (total) {
      const countEl = document.getElementById("stat-page-count");
      if (countEl) countEl.textContent = total;
    }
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
    if (n === 1) {
      detailsThumbImg.src = thumbUrl(1) + "?t=" + Date.now();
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
      // While the AI tab is not on screen (display:none), scrollHeight/
      // scrollTop/clientHeight all read 0 — the "near bottom" check would
      // spuriously read true and force scrollTop on a pane nobody sees
      // (finding 8). offsetParent is null exactly while a display:none
      // ancestor hides the pane; showTab() does its own one-off
      // scroll-to-bottom when the AI tab is activated instead.
      if (streamPane.offsetParent !== null) {
        const nearBottom =
          streamPane.scrollHeight - streamPane.scrollTop - streamPane.clientHeight < 80;
        if (nearBottom) streamPane.scrollTop = streamPane.scrollHeight;
      }
    });
  }

  function clearStream(title) {
    streamTitle.textContent = title;
    while (streamPane.firstChild !== caret) streamPane.removeChild(streamPane.firstChild);
    pendingItems = [];
    thinkSpan = null;
  }

  // ================================================================
  // Text tab — the active run's per-page text, or a non-active run
  // fetched statically when the AI tab asks to "view this run's text".
  // ================================================================
  // null means "showing the live/active run" (the normal, streaming
  // behaviour); a number pins the tab to that run's static snapshot.
  let textViewRunId = null;

  function viewingActiveRunText() {
    return textViewRunId === null || textViewRunId === activeRunId;
  }

  function updateTextTabButtons() {
    const viewingOther = !viewingActiveRunText();
    textRunIndicator.classList.toggle("hidden", !viewingOther);
    // Activate must never be offered while the document has anything in
    // flight (finding 1) — the server enforces the same rule, but the
    // button should not dangle around only to 409.
    textMakeActiveBtn.classList.toggle("hidden", !viewingOther || docInFlight());
    textDownloadBtn.classList.toggle("hidden", viewingOther || status !== "done");
    if (viewingOther) {
      const run = ocrRuns.get(textViewRunId);
      textRunIndicator.textContent = run
        ? `Viewing run #${textViewRunId} (${run.model}) — not active`
        : `Viewing run #${textViewRunId} — not active`;
    }
  }

  function addPageText(n, st, text, page) {
    let block = pageTexts.querySelector(`[data-page="${n}"]`);
    if (!block) {
      block = document.createElement("div");
      block.className = "page-text-block";
      block.dataset.page = n;
      pageTexts.appendChild(block);
    }
    const chars = text ? text.length : 0;
    const statsText = pageStatsText(page);
    block.innerHTML = `<h4>Page ${n}<span class="page-char-count">${chars} chars` +
      (statsText ? ` · ${statsText}` : "") + `</span></h4>`;
    if (text) {
      const pre = document.createElement("pre");
      pre.textContent = text;
      block.appendChild(pre);
    } else {
      block.insertAdjacentHTML("beforeend",
        `<p class="page-text-empty">${st === "empty" ? "(blank page)" : "(no text)"}</p>`);
    }
    resultsPanel.classList.remove("hidden");
    textEmptyHint.classList.add("hidden");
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
          if (!viewingActiveRunText()) return; // superseded by a run switch
          if (d.status === "done" || d.status === "empty")
            addPageText(n, d.status, d.text, d);
        })
        .catch(() => {})
        .finally(() => { textInFlight--; pumpTextQueue(); });
    }
  }

  function queuePageText(n) {
    if (!viewingActiveRunText()) return;
    textQueue.push(n);
    pumpTextQueue();
  }

  function loadAllTexts() {
    for (let n = 1; n <= pageCount; n++) queuePageText(n);
  }

  // Fetch-generation guard: a slow fetch for an older selection must
  // never clobber a newer one that resolved first.
  let textViewGen = 0;

  function renderActiveRunText() {
    textViewRunId = null;
    textViewGen++;
    pageTexts.innerHTML = "";
    resultsPanel.classList.add("hidden");
    textEmptyHint.classList.remove("hidden");
    updateTextTabButtons();
    // Re-fetch regardless of terminal status (finding 7): a mid-job OCR
    // run has already recognized some pages, and page_text just returns
    // whatever status/text exists for each — queuePageText/addPageText
    // silently skip anything not yet 'done'/'empty', so this is safe (and
    // cheap, via the existing fetch limiter) to call unconditionally.
    // Switching back from a static run view mid-job would otherwise show
    // an empty Text tab until the document finishes.
    loadAllTexts();
  }

  function viewRunText(runId) {
    location.hash = "text";
    if (runId === activeRunId) { renderActiveRunText(); return; }
    textViewRunId = runId;
    updateTextTabButtons();
    const myGen = ++textViewGen;
    pageTexts.innerHTML = "";
    resultsPanel.classList.remove("hidden");
    textEmptyHint.classList.add("hidden");
    fetch(runPagesUrl(runId))
      .then((r) => r.json())
      .then((d) => {
        if (myGen !== textViewGen) return;
        pageTexts.innerHTML = "";
        if (!d.pages || !d.pages.length) {
          textEmptyHint.classList.remove("hidden");
          resultsPanel.classList.add("hidden");
          return;
        }
        for (const p of d.pages) addPageText(p.page_no, p.status, p.text, p);
      })
      .catch(() => {});
  }

  // Whether the document has anything in flight right now — Activate
  // must refuse while true (finding 1): the server enforces this too
  // (routes.activate_run 409s, db.set_active_run's own atomic check), but
  // the button must not even offer an action the server will reject.
  function docInFlight() {
    return status === "queued" || status === "rendering" || status === "ocr";
  }

  // Applies a freshly-activated run's data to every bit of doc-level UI
  // that described the *previous* active run (finding 9) — the response
  // from POST .../activate already carries the full row, so this needs
  // no extra fetch.
  function fmtSPerPage(ms) {
    if (!ms || !pageCount) return null;
    return (ms / 1000 / pageCount).toFixed(2) + " s/page";
  }
  function updateRenderOcrStats(run) {
    const renderEl = document.getElementById("stat-render-time");
    const ocrEl = document.getElementById("stat-ocr-time");
    if (renderEl) {
      const perPage = fmtSPerPage(run.render_ms);
      renderEl.textContent = run.render_ms
        ? (run.render_ms / 1000).toFixed(1) + " s" + (perPage ? ` (${perPage})` : "")
        : "–";
    }
    if (ocrEl) {
      const perPage = fmtSPerPage(run.ocr_ms);
      ocrEl.textContent = run.ocr_ms
        ? (run.ocr_ms / 1000).toFixed(1) + " s" + (perPage ? ` (${perPage})` : "")
        : "–";
    }
  }
  function applyActivatedRun(run) {
    activeRunId = run.id;
    setStatus("done");
    const modelEl = document.getElementById("stat-active-model");
    if (modelEl) modelEl.textContent = run.model;
    const subModel = document.getElementById("doc-sub-model");
    if (subModel) subModel.textContent = run.model;
    const subDpi = document.getElementById("doc-sub-dpi");
    if (subDpi && run.dpi) subDpi.textContent = run.dpi;
    updateRenderOcrStats(run);
  }

  textMakeActiveBtn.addEventListener("click", () => {
    if (textViewRunId === null) return;
    const runId = textViewRunId;
    textMakeActiveBtn.disabled = true;
    post(runActivateUrl(runId))
      .then((res) => {
        applyActivatedRun(res.run);
        return loadRuns();
      })
      .then(() => {
        renderActiveRunText();
        renderRunList();
      })
      .catch((err) => alert(err.message))
      .finally(() => { textMakeActiveBtn.disabled = false; });
  });

  // ================================================================
  // AI tab — launchers, merged run list, live view, compare
  // ================================================================

  // ---- launcher: new OCR run ----
  const newRunModelSel = document.getElementById("new-run-model");
  const newRunDpiSel = document.getElementById("new-run-dpi");
  const newRunLangsInput = document.getElementById("new-run-langs");
  const newRunBtn = document.getElementById("new-run-btn");
  const newRunError = document.getElementById("new-run-error");

  fetch(data.modelsUrl)
    .then((r) => r.json())
    .then(({ models }) => {
      newRunModelSel.innerHTML = "";
      for (const m of models) {
        const opt = document.createElement("option");
        opt.value = m.id;
        opt.textContent = m.label || m.id;
        if (m.default) opt.selected = true;
        newRunModelSel.appendChild(opt);
      }
      toggleLangsVisibility();
    })
    .catch(() => {});

  function toggleLangsVisibility() {
    newRunLangsInput.classList.toggle("hidden", newRunModelSel.value !== TESSERACT_MODEL_ID);
  }
  newRunModelSel.addEventListener("change", toggleLangsVisibility);

  newRunBtn.addEventListener("click", () => {
    newRunError.classList.add("hidden");
    newRunBtn.disabled = true;
    post(data.newRunUrl, {
      model: newRunModelSel.value,
      dpi: newRunDpiSel.value,
      langs: newRunLangsInput.value.trim(),
    })
      .then(() => {
        setStatus("queued");
        caption.textContent = queuedCaption(0);
        renderActiveRunText();
        return loadRuns();
      })
      .then(() => ensureConnected())
      .catch((err) => {
        newRunError.textContent = err.message;
        newRunError.classList.remove("hidden");
      })
      .finally(() => { newRunBtn.disabled = false; });
  });

  // ---- run list state ----
  const runListRows = document.getElementById("run-list-rows");
  const compareBtn = document.getElementById("compare-btn");

  function upsertRun(row) {
    ocrRuns.set(row.id, row);
  }

  // Keeps the client's notion of the active run in sync with the server
  // (finding 4) — deleting the active run (or activating a different
  // one) moves it server-side, and without this the Text tab's
  // "viewing/active" indicator and the run list's highlighted row would
  // stay pointed at a run that is no longer active, or no longer exists.
  function syncActiveRunId(next) {
    if (next === activeRunId) return;
    activeRunId = next;
    updateTextTabButtons();
  }

  function loadRuns() {
    return fetch(runsListUrl)
      .then((r) => r.json())
      .then(({ runs, active_run_id }) => {
        for (const row of runs) upsertRun(row);
        if (active_run_id !== undefined) syncActiveRunId(active_run_id);
        renderRunList();
        return runs;
      })
      .catch(() => []);
  }

  function stopUrlFor(kind, id) {
    return kind === "ocr" ? `${docUrl}/stop` : summaryStopUrl(id);
  }

  function isRunning(kind, status) {
    return kind === "ocr"
      ? ["queued", "rendering", "ocr"].includes(status)
      : ["queued", "running"].includes(status);
  }

  function ratingStars(kind, id, rating) {
    const wrap = document.createElement("span");
    wrap.className = "rating-stars";
    for (let i = 1; i <= 5; i++) {
      const star = document.createElement("button");
      star.type = "button";
      star.className = "rating-star" + (rating && i <= rating ? " filled" : "");
      star.textContent = rating && i <= rating ? "★" : "☆";
      star.title = `Rate ${i}`;
      star.addEventListener("click", () => {
        const next = rating === i ? null : i;
        const url = kind === "ocr" ? runRatingUrl(id) : summaryRatingUrl(id);
        post(url, { rating: next })
          .then(() => {
            if (kind === "ocr") {
              const row = ocrRuns.get(id);
              if (row) row.rating = next;
            } else {
              const entry = summaries.get(id);
              if (entry) entry.row.rating = next;
            }
            renderRunList();
          })
          .catch((err) => alert(err.message || "Could not save rating."));
      });
      wrap.appendChild(star);
    }
    return wrap;
  }

  function notesInput(kind, id, notes) {
    const input = document.createElement("input");
    input.type = "text";
    input.className = "notes-input";
    input.placeholder = "notes…";
    input.maxLength = 500; // server truncates to the same length regardless
    input.value = notes || "";
    // Row key used by renderRunList() to find this exact input again
    // after a full rebuild and restore whatever the user was mid-typing
    // (finding 5) — kind is part of the key since an OCR run and a
    // summary can otherwise share the same numeric id.
    input.dataset.rowKey = `${kind}:${id}`;
    input.addEventListener("change", () => {
      const url = kind === "ocr" ? runNotesUrl(id) : summaryNotesUrl(id);
      post(url, { notes: input.value.trim() })
        .then(() => {
          if (kind === "ocr") {
            const row = ocrRuns.get(id);
            if (row) row.notes = input.value.trim() || null;
          } else {
            const entry = summaries.get(id);
            if (entry) entry.row.notes = input.value.trim() || null;
          }
        })
        .catch((err) => alert(err.message || "Could not save notes."));
    });
    return input;
  }

  function actionBtn(label, cls, onClick, title) {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "btn " + cls;
    b.textContent = label;
    if (title) b.title = title;
    b.addEventListener("click", onClick);
    return b;
  }

  // Removes one entry from the compare selection, if present, and closes
  // a currently-open compare panel rather than leave it describing a row
  // that no longer exists (finding 3).
  function pruneCompareSelection(kind, id) {
    const idx = selectedForCompare.findIndex((s) => s.kind === kind && s.id === id);
    if (idx === -1) return;
    selectedForCompare.splice(idx, 1);
    compareBtn.disabled = selectedForCompare.length !== 2;
    const panel = document.getElementById("ai-compare");
    if (panel && !panel.classList.contains("hidden")) {
      panel.classList.add("hidden");
    }
  }

  function rowActions(kind, row) {
    const wrap = document.createElement("span");
    wrap.className = "runlist-actions";
    if (isRunning(kind, row.status)) {
      wrap.appendChild(actionBtn("■ Stop", "btn-danger-ghost", () => {
        if (!confirm("Stop this job?")) return;
        post(stopUrlFor(kind, row.id)).then(() => { loadRuns(); loadSummaries(); });
      }));
      return wrap;
    }
    if (kind === "ocr") {
      wrap.appendChild(actionBtn("👁 Text", "btn-ghost", () => viewRunText(row.id),
        "View this run's text"));
      // Hidden while the document has anything in flight (finding 1) —
      // the server refuses too (routes.activate_run 409s), but the
      // button should not dangle around only to fail.
      if (row.status === "done" && row.id !== activeRunId && !docInFlight()) {
        wrap.appendChild(actionBtn("✓ Activate", "btn-ghost", () => {
          post(runActivateUrl(row.id))
            .then((res) => {
              applyActivatedRun(res.run);
              return loadRuns();
            })
            .then(() => { if (viewingActiveRunText()) renderActiveRunText(); })
            .then(() => renderRunList())
            .catch((err) => alert(err.message));
        }, "Make this the active run"));
      }
    }
    wrap.appendChild(actionBtn("↻ Re-run", "btn-ghost", () => {
      const url = kind === "ocr" ? data.newRunUrl : data.summarizeUrl;
      const payload = kind === "ocr"
        ? { model: row.model, dpi: row.dpi, langs: row.langs || "" }
        : { model: row.model, preset: row.preset, instruction: row.instruction || "",
            output_language: row.output_language || "" };
      post(url, payload)
        .then(() => { loadRuns(); loadSummaries(); ensureConnected(); })
        .catch((err) => alert(err.message || "Re-run failed."));
    }));
    wrap.appendChild(actionBtn("🗑", "btn-danger-ghost", () => {
      if (!confirm("Delete this record?")) return;
      const url = kind === "ocr" ? runDeleteUrl(row.id) : summaryDeleteUrl(row.id);
      post(url).then(() => {
        pruneCompareSelection(kind, row.id);
        if (kind === "ocr") {
          ocrRuns.delete(row.id);
          renderRunList();
          loadRuns(); // reconcile active_run_id if it moved
        } else {
          // Match the old (pre-run-list) delete behaviour (finding 2):
          // reassign activeSummary away from the deleted id and
          // re-render both the tab strip and the detail body, or they
          // are left pointing at a summary that no longer exists.
          summaries.delete(row.id);
          if (activeSummary === row.id) {
            const rest = [...summaries.keys()].sort((a, b) => b - a);
            activeSummary = rest.length ? rest[0] : null;
          }
          renderTabs();
          renderBody();
          renderRunList();
        }
      }).catch((err) => alert(err.message || "Delete failed."));
    }, "Delete this record"));
    return wrap;
  }

  function tokTallyText(row) {
    if (!row.prompt_tokens && !row.eval_tokens) return "–";
    return `${row.prompt_tokens || 0}→${row.eval_tokens || 0}`;
  }

  function tokPerSecText(kind, row) {
    if (kind === "summary") {
      if (row.eval_tokens && row.eval_ms) return (row.eval_tokens / (row.eval_ms / 1000)).toFixed(1);
      return "–";
    }
    // OCR has no eval_ms — approximate with ocr_ms (labelled, per plan).
    if (row.eval_tokens && row.ocr_ms) {
      return (row.eval_tokens / (row.ocr_ms / 1000)).toFixed(1) + "*";
    }
    return "–";
  }

  // Mixed OCR-vs-summary compare is not meaningful (orchestrator
  // decision, finding 10a) — the first selection pins the kind for the
  // second.
  function toggleCompareSelection(kind, id, checked) {
    const idx = selectedForCompare.findIndex((s) => s.kind === kind && s.id === id);
    if (checked && idx === -1) {
      if (selectedForCompare.length >= 2) return false;
      if (selectedForCompare.length === 1 && selectedForCompare[0].kind !== kind) return false;
      selectedForCompare.push({ kind, id });
    } else if (!checked && idx !== -1) {
      selectedForCompare.splice(idx, 1);
    }
    compareBtn.disabled = selectedForCompare.length !== 2;
    return true;
  }

  function renderRunRow(kind, id, row) {
    const el = document.createElement("div");
    el.className = "runlist-row" + (kind === "ocr" && id === activeRunId ? " runlist-active" : "");

    const checkbox = document.createElement("input");
    checkbox.type = "checkbox";
    checkbox.checked = selectedForCompare.some((s) => s.kind === kind && s.id === id);
    const otherKindPicked = selectedForCompare.length === 1 && selectedForCompare[0].kind !== kind;
    checkbox.disabled = !checkbox.checked
      && (selectedForCompare.length >= 2 || otherKindPicked);
    if (otherKindPicked) checkbox.title = "Compare works within one kind at a time";
    checkbox.addEventListener("change", () => {
      if (!toggleCompareSelection(kind, id, checkbox.checked)) checkbox.checked = false;
      renderRunList();
    });
    el.appendChild(checkbox);

    const kindEl = document.createElement("span");
    kindEl.className = "job-kind";
    kindEl.textContent = kind === "ocr" ? "OCR" : "Summary";
    el.appendChild(kindEl);

    const modelEl = document.createElement("span");
    modelEl.className = "job-model";
    modelEl.title = row.model || "";
    modelEl.textContent = row.model || "–";
    el.appendChild(modelEl);

    const engineEl = document.createElement("span");
    engineEl.className = "job-model";
    engineEl.textContent = kind === "ocr"
      ? [row.engine, row.langs].filter(Boolean).join(" · ")
      : [row.preset_label || row.preset || "–", languageLabel(row)].join(" · ");
    el.appendChild(engineEl);

    const statusEl = document.createElement("span");
    statusEl.className = "badge badge-" + row.status;
    statusEl.textContent = row.status;
    el.appendChild(statusEl);

    const durationEl = document.createElement("span");
    durationEl.className = "job-meta";
    durationEl.textContent = fmtDuration(row.total_ms) || "–";
    el.appendChild(durationEl);

    const tokensEl = document.createElement("span");
    tokensEl.className = "job-meta";
    tokensEl.textContent = tokTallyText(row);
    el.appendChild(tokensEl);

    const tokSEl = document.createElement("span");
    tokSEl.className = "job-meta";
    tokSEl.textContent = tokPerSecText(kind, row);
    if (kind === "ocr") tokSEl.title = "Approximate: eval_tokens / ocr_ms (no separate eval timer for OCR)";
    el.appendChild(tokSEl);

    el.appendChild(ratingStars(kind, id, row.rating));
    el.appendChild(notesInput(kind, id, row.notes));
    el.appendChild(rowActions(kind, row));

    return el;
  }

  function renderRunList() {
    // A full rebuild replaces every row's DOM node wholesale, which would
    // otherwise blur (and discard the caret position of) a notes-input
    // the user is mid-typing in every time an SSE event triggers a
    // re-render (finding 5). Capture it before rebuilding and restore
    // value + focus + caret to whichever new input carries the same
    // kind:id key afterwards.
    const active = document.activeElement;
    let restore = null;
    if (active && active.classList && active.classList.contains("notes-input")) {
      restore = {
        key: active.dataset.rowKey,
        value: active.value,
        start: active.selectionStart,
        end: active.selectionEnd,
      };
    }

    const entries = [];
    for (const [id, row] of ocrRuns) entries.push({ kind: "ocr", id, row, created_at: row.created_at });
    for (const [id, entry] of summaries) entries.push({ kind: "summary", id, row: entry.row, created_at: entry.row.created_at });
    entries.sort((a, b) => {
      const byTime = (b.created_at || "").localeCompare(a.created_at || "");
      if (byTime) return byTime;
      return b.id - a.id;
    });
    runListRows.innerHTML = "";
    if (!entries.length) {
      const empty = document.createElement("p");
      empty.className = "jobs-empty";
      empty.textContent = "No runs or summaries yet.";
      runListRows.appendChild(empty);
      return;
    }
    for (const entry of entries) {
      runListRows.appendChild(renderRunRow(entry.kind, entry.id, entry.row));
    }

    if (restore) {
      const el = runListRows.querySelector(
        `.notes-input[data-row-key="${restore.key}"]`);
      if (el) {
        el.value = restore.value;
        el.focus();
        el.setSelectionRange(restore.start, restore.end);
      }
    }
  }

  compareBtn.addEventListener("click", () => renderCompare());
  document.getElementById("compare-close-btn").addEventListener("click", () => {
    document.getElementById("ai-compare").classList.add("hidden");
  });

  function languageLabel(row) {
    return row.output_language || "same";
  }

  function entryLabel(kind, row) {
    return kind === "ocr"
      ? `${row.model} · run #${row.id}`
      : `${row.model} · ${row.preset_label || row.preset} · #${row.id}`;
  }

  function compareMetricsFor(kind, row) {
    const bits = [];
    if (kind === "summary") bits.push("lang " + languageLabel(row));
    bits.push(fmtDuration(row.total_ms) || "– duration");
    bits.push(tokTallyText(row) + " tokens");
    bits.push(tokPerSecText(kind, row) + " tok/s");
    bits.push("rating " + (row.rating ? "★".repeat(row.rating) : "–"));
    return bits.join(" · ");
  }

  function comparePageBlock(pageNo, page) {
    const block = document.createElement("div");
    block.className = "page-text-block compare-page-block";
    const chars = page && page.text ? page.text.length : null;
    const statsText = pageStatsText(page);
    const headerBits = [];
    if (chars !== null) headerBits.push(`${chars} chars`);
    if (statsText) headerBits.push(statsText);
    block.innerHTML = `<h4>Page ${pageNo}` +
      (headerBits.length ? `<span class="page-char-count">${headerBits.join(" · ")}</span>` : "") +
      `</h4>`;
    const pre = document.createElement("pre");
    if (!page) pre.textContent = "(missing from this run)";
    else pre.textContent = page.text || (page.status === "empty" ? "(blank page)" : "(no text)");
    block.appendChild(pre);
    return block;
  }

  function renderCompare() {
    if (selectedForCompare.length !== 2) return;
    const panel = document.getElementById("ai-compare");
    const metricsEl = document.getElementById("compare-metrics");
    const columnsEl = document.getElementById("compare-columns");
    panel.classList.remove("hidden");
    metricsEl.innerHTML = "";
    columnsEl.innerHTML = "";
    columnsEl.classList.remove("compare-columns-paged");

    const fetches = selectedForCompare.map(({ kind, id }) => {
      if (kind === "ocr") {
        return fetch(runPagesUrl(id)).then((r) => {
          if (!r.ok) throw new Error(`Could not load run #${id}.`);
          return r.json();
        });
      }
      // A summary missing from the local map (e.g. deleted from under
      // this compare — finding 10c) must fail the same way a failed
      // fetch would, not silently render as "(not found)" alongside a
      // perfectly good other column.
      const entry = summaries.get(id);
      if (!entry) return Promise.reject(new Error(`Summary #${id} is no longer available.`));
      return Promise.resolve({ summary: entry.row });
    });

    Promise.all(fetches).then(([a, b]) => {
      for (let i = 0; i < 2; i++) {
        const { kind } = selectedForCompare[i];
        const row = kind === "ocr" ? (i === 0 ? a : b).run : (i === 0 ? a : b).summary;
        if (!row) continue;
        const label = document.createElement("div");
        label.className = "compare-metric-col";
        label.innerHTML = `<strong>${esc(entryLabel(kind, row))}</strong>` +
          `<span>${esc(compareMetricsFor(kind, row))}</span>`;
        metricsEl.appendChild(label);
      }

      const kind = selectedForCompare[0].kind;
      if (kind === "ocr") {
        // One grid row per page number, up to the higher of the two
        // runs' page counts, with an empty cell where a run lacks that
        // page (finding 10b) — a single scroll container so the two
        // sides line up and scroll together, rather than two
        // independently-scrolling columns.
        columnsEl.classList.add("compare-columns-paged");
        const pagesA = a.pages || [];
        const pagesB = b.pages || [];
        const mapA = new Map(pagesA.map((p) => [p.page_no, p]));
        const mapB = new Map(pagesB.map((p) => [p.page_no, p]));
        const maxPage = Math.max(
          0, ...pagesA.map((p) => p.page_no), ...pagesB.map((p) => p.page_no));
        for (let n = 1; n <= maxPage; n++) {
          columnsEl.appendChild(comparePageBlock(n, mapA.get(n)));
          columnsEl.appendChild(comparePageBlock(n, mapB.get(n)));
        }
      } else {
        for (let i = 0; i < 2; i++) {
          const row = (i === 0 ? a : b).summary;
          const col = document.createElement("div");
          col.className = "compare-col";
          const pre = document.createElement("pre");
          pre.className = "compare-summary-text";
          pre.textContent = row.text || "";
          col.appendChild(pre);
          columnsEl.appendChild(col);
        }
      }
    }).catch((err) => {
      // Leave the panel open but replace its contents with a visible
      // message rather than a half-populated or blank compare (finding
      // 3/10c).
      metricsEl.innerHTML = "";
      columnsEl.innerHTML = "";
      columnsEl.classList.remove("compare-columns-paged");
      const box = document.createElement("p");
      box.className = "error-box";
      box.textContent = err.message || "Could not load the selected items for comparison.";
      metricsEl.appendChild(box);
    });
  }

  // ---- launcher: new summary (unchanged behaviour, relocated) ----
  const modelSel = document.getElementById("summary-model");
  const presetSel = document.getElementById("summary-preset");
  const languageSel = document.getElementById("summary-language");
  const instructionEl = document.getElementById("summary-instruction");
  const summarizeBtn = document.getElementById("summarize-btn");
  const tabsEl = document.getElementById("summary-tabs");
  const bodyEl = document.getElementById("summary-body");
  const emptyEl = document.getElementById("summary-empty");
  const summaryErr = document.getElementById("summary-error");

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
      (row.instruction ? ` · "${esc(row.instruction)}"` : "") + `</span>`;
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
        renderRunList();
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
      output_language: languageSel.value,
    })
      .then(({ summary }) => {
        upsertSummary(summary);
        activeSummary = summary.id;
        renderTabs();
        renderBody();
        renderRunList();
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
        const caretEl = el.querySelector(".caret");
        el.innerHTML = md(entry.text);
        if (caretEl) el.appendChild(caretEl);
        return;
      }
    }
    renderBody();
  }

  // ================================================================
  // Snapshot / SSE
  // ================================================================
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
    if (s.runs) {
      for (const row of s.runs) upsertRun(row);
    }
    if (s.doc && s.doc.active_run_id !== undefined) syncActiveRunId(s.doc.active_run_id);
    renderRunList();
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
    updateAiActivityDot();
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
      renderRunList();
      updateAiActivityDot();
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
      renderRunList();
      updateAiActivityDot();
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
        renderRunList();
      }
      updateAiActivityDot();
      maybeDisconnect();
    });
    es.addEventListener("status", (e) => {
      const d = JSON.parse(e.data);
      setStatus(d.status);
      if (d.run_id) {
        const row = ocrRuns.get(d.run_id);
        if (row) { row.status = d.status; renderRunList(); }
      }
    });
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
      if (viewingActiveRunText()) addPageText(d.page, d.status, d.text, d);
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
      if (d.run_id) activeRunId = d.run_id;
      loadRuns();
      updateTextTabButtons();
      // The server keeps the stream open while a summary is still running.
      maybeDisconnect();
    });
    es.addEventListener("error", (e) => {
      if (e.data) {
        setStatus("error", JSON.parse(e.data).message);
        caret.style.display = "none";
        loadRuns();
        maybeDisconnect();
      }
      // Without data it's a transport error: EventSource auto-reconnects
      // and the next snapshot restores state.
    });
  }

  // Initial paint from server-rendered data, then go live.
  setStatus(status, data.error || null);
  ensureGrid(pageCount);
  loadRuns();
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
      updateAiActivityDot();
      if (anySummaryActive()) ensureConnected();
    });
  } else {
    connect();
  }
})();
