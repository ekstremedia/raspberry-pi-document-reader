// Jobs page: merged OCR/summary queue view, pause/resume, per-row
// stop/re-run/delete. Vanilla JS + SSE, matching document.js's pattern —
// one EventSource on the reserved global channel, snapshot-on-subscribe.
(function () {
  "use strict";
  const root = document.body.dataset.root; // ends with "/"
  const data = document.getElementById("jobs-data").dataset;

  const rowsEl = document.getElementById("job-rows");
  const pauseBtn = document.getElementById("pause-toggle");
  const banner = document.getElementById("paused-banner");

  const RUNNING_OCR = new Set(["queued", "rendering", "ocr"]);
  const RUNNING_SUMMARY = new Set(["queued", "running"]);

  // Coarse page-granularity progress pushed on the global channel,
  // keyed "kind:id" — patched directly onto a running row's metrics
  // cell by the job_progress listener below, and consulted here so a
  // full re-render (fetchJobs/snapshot) shows the same thing instead of
  // reverting to the static "running…" (finding 1b).
  const progress = {};
  const jobKey = (kind, id) => `${kind}:${id}`;

  function isActive(job) {
    // OCR: only the document's *active* run counts — a queued/rendering/
    // ocr row that somehow is not the active run must not offer Stop,
    // which always acts on the document's active run (finding 13).
    if (job.kind === "ocr") return job.is_active === true && RUNNING_OCR.has(job.status);
    return RUNNING_SUMMARY.has(job.status);
  }

  function formatMs(ms) {
    if (ms === null || ms === undefined) return "–";
    if (ms < 1000) return ms + " ms";
    return (ms / 1000).toFixed(1) + " s";
  }

  function statusText(job) {
    if (job.status === "queued") {
      const pos = job.queue_position;
      return pos === 0 || pos ? `queued (#${pos + 1})` : "queued";
    }
    return job.status;
  }

  function progressText(p) {
    if (!p) return null;
    const phase = p.phase || "working";
    return p.total ? `${phase}: page ${p.current}/${p.total}` : phase;
  }

  function metricsText(job) {
    if (isActive(job)) {
      if (job.status === "queued") return "waiting…";
      return progressText(progress[jobKey(job.kind, job.id)]) || "running…";
    }
    const bits = [];
    if (job.total_ms !== null && job.total_ms !== undefined) bits.push(formatMs(job.total_ms));
    if (job.prompt_tokens || job.eval_tokens) {
      bits.push(`${job.prompt_tokens || 0}→${job.eval_tokens || 0} tok`);
    }
    if (job.error) bits.push(job.error);
    return bits.length ? bits.join(" · ") : "–";
  }

  function actionsFor(job) {
    const wrap = document.createElement("div");
    wrap.className = "job-actions";
    if (isActive(job)) {
      const stop = document.createElement("button");
      stop.className = "btn btn-danger-ghost";
      stop.textContent = "■ Stop";
      stop.addEventListener("click", () => {
        if (!confirm("Stop this job?")) return;
        const url = job.kind === "ocr"
          ? `${root}doc/${job.doc_id}/stop`
          : `${root}doc/${job.doc_id}/summary/${job.id}/stop`;
        post(url).then((r) => {
          if (!r.ok) return r.json().then((d) => alert(d.error || "Stop failed."));
          fetchJobs();
        }).catch(() => alert("Stop failed — network error."));
      });
      wrap.appendChild(stop);
      return wrap;
    }
    const rerun = document.createElement("button");
    rerun.className = "btn btn-ghost";
    rerun.textContent = "↻ Re-run";
    rerun.addEventListener("click", () => {
      const url = job.kind === "ocr"
        ? `${root}doc/${job.doc_id}/runs`
        : `${root}doc/${job.doc_id}/summarize`;
      const payload = job.kind === "ocr"
        ? { model: job.model, dpi: job.dpi, langs: job.langs || "" }
        : { model: job.model, preset: job.preset, instruction: job.instruction || "" };
      postJson(url, payload).then((r) => {
        if (!r.ok) return r.json().then((d) => alert(d.error || "Re-run failed."));
        fetchJobs();
      }).catch(() => alert("Re-run failed — network error."));
    });
    wrap.appendChild(rerun);

    const del = document.createElement("button");
    del.className = "btn btn-danger-ghost";
    del.textContent = "🗑";
    del.title = "Delete this run's record";
    del.addEventListener("click", () => {
      if (!confirm("Delete this job's record?")) return;
      const url = job.kind === "ocr"
        ? `${root}doc/${job.doc_id}/run/${job.id}/delete`
        : `${root}doc/${job.doc_id}/summary/${job.id}/delete`;
      post(url).then((r) => {
        if (!r.ok) return r.json().then((d) => alert(d.error || "Delete failed."));
        fetchJobs();
      }).catch(() => alert("Delete failed — network error."));
    });
    wrap.appendChild(del);
    return wrap;
  }

  function post(url) {
    return fetch(url, { method: "POST", headers: { Accept: "application/json" } });
  }
  function postJson(url, body) {
    return fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json", Accept: "application/json" },
      body: JSON.stringify(body),
    });
  }

  function renderRow(job) {
    const row = document.createElement("div");
    row.className = "job-row" + (isActive(job) ? " job-active" : "");
    row.dataset.jobKey = jobKey(job.kind, job.id);

    const time = document.createElement("span");
    time.className = "job-time";
    time.textContent = (job.created_at || "").slice(5) || "–";
    time.title = job.created_at || "";
    row.appendChild(time);

    const doc = document.createElement("a");
    doc.className = "job-doc";
    doc.href = `${root}doc/${job.doc_id}`;
    doc.textContent = job.doc_name;
    doc.title = job.doc_name;
    row.appendChild(doc);

    const kind = document.createElement("span");
    kind.className = "job-kind";
    kind.textContent = job.kind === "ocr" ? "OCR" : "Summary";
    row.appendChild(kind);

    const model = document.createElement("span");
    model.className = "job-model";
    model.textContent = job.model || "–";
    model.title = job.model || "";
    row.appendChild(model);

    const status = document.createElement("span");
    status.className = "badge badge-" + job.status;
    status.textContent = statusText(job);
    row.appendChild(status);

    const meta = document.createElement("span");
    meta.className = "job-meta";
    meta.dataset.role = "meta";
    meta.textContent = metricsText(job);
    row.appendChild(meta);

    row.appendChild(actionsFor(job));
    return row;
  }

  function render(state) {
    banner.classList.toggle("hidden", !state.queue_paused);
    pauseBtn.textContent = state.queue_paused ? "▶ Resume queue" : "⏸ Pause queue";
    pauseBtn.dataset.paused = state.queue_paused ? "1" : "";

    rowsEl.innerHTML = "";
    if (!state.jobs || !state.jobs.length) {
      const empty = document.createElement("p");
      empty.className = "jobs-empty";
      empty.textContent = "No jobs yet.";
      rowsEl.appendChild(empty);
      return;
    }
    for (const job of state.jobs) rowsEl.appendChild(renderRow(job));
  }

  // A slow fetchJobs() resolving after a newer one (or a fresher SSE
  // snapshot) must never overwrite it with stale data — every call that
  // actually renders bumps the generation counter; a fetch only applies
  // its result if it is still the most recent one in flight (finding 7,
  // matching the stale-response guard document.js uses for its own
  // fetches).
  let jobsFetchGen = 0;
  function applyState(state) {
    jobsFetchGen++;
    render(state);
  }
  function fetchJobs() {
    const myGen = ++jobsFetchGen;
    fetch(data.jobsUrl)
      .then((r) => r.json())
      .then((state) => {
        if (myGen !== jobsFetchGen) return; // superseded by a newer call
        render(state);
      })
      .catch(() => {});
  }

  pauseBtn.addEventListener("click", () => {
    const url = pauseBtn.dataset.paused ? data.resumeUrl : data.pauseUrl;
    post(url).then(fetchJobs);
  });

  // ----- live updates -----
  const es = new EventSource(data.eventsUrl);
  es.addEventListener("snapshot", (e) => applyState(JSON.parse(e.data)));
  // Job lifecycle / pause events don't carry the full list — just
  // trigger a fresh snapshot fetch, same as a reconnect would. job_queued
  // fires for every enqueue, including while paused — the only signal an
  // open Jobs page gets in that case (finding 1a).
  ["job_queued", "job_started", "job_finished", "queue_paused", "queue_resumed"].forEach((ev) =>
    es.addEventListener(ev, fetchJobs)
  );
  es.addEventListener("job_progress", (e) => {
    const d = JSON.parse(e.data);
    progress[jobKey(d.kind, d.id)] = d;
    const row = rowsEl.querySelector(`[data-job-key="${jobKey(d.kind, d.id)}"]`);
    const meta = row && row.querySelector('[data-role="meta"]');
    if (meta) meta.textContent = progressText(d) || meta.textContent;
  });
})();
