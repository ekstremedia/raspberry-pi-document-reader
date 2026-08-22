// Settings page: installed models (pull/delete/unload), Ollama host,
// page defaults, and Tesseract languages. Vanilla JS + fetch, matching
// jobs.js's pattern; pull progress reuses the same global SSE channel.
(function () {
  "use strict";
  const root = document.body.dataset.root; // ends with "/"
  const data = document.getElementById("settings-data").dataset;

  function post(url, body) {
    return fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json", Accept: "application/json" },
      body: JSON.stringify(body || {}),
    });
  }

  // Namespaced model names ("user/model:tag") contain a literal "/" that
  // Flask's <path:model> route wants intact; encodeURIComponent() would
  // percent-encode it to %2F, which Apache 404s on when
  // AllowEncodedSlashes is unset. Encode each path segment, keep the "/".
  function encodeModelPath(m) {
    return m.split("/").map(encodeURIComponent).join("/");
  }

  function formatBytes(n) {
    if (!n) return "–";
    const units = ["B", "KB", "MB", "GB"];
    let size = n;
    let i = 0;
    while (size >= 1024 && i < units.length - 1) {
      size /= 1024;
      i++;
    }
    return i === 0 ? `${size.toFixed(0)} ${units[i]}` : `${size.toFixed(1)} ${units[i]}`;
  }

  // ----- Models section -----
  const modelRows = document.getElementById("model-rows");
  const pullRows = document.getElementById("pull-rows");
  const activePulls = {}; // model -> latest pull dict, kept across refreshes

  function capabilitiesText(m) {
    const bits = [];
    if (m.vision) bits.push("vision");
    if (m.thinking) bits.push("thinking");
    return bits.length ? bits.join(", ") : "–";
  }

  // finding 15: "resident (until 2026-08-22T18:15:32+02:00)" is not
  // something a human reads at a glance — express it relative to now,
  // the way a countdown actually gets used ("unloads in ~4 min").
  function residentLabel(expiresAt) {
    if (!expiresAt) return "resident";
    const ms = new Date(expiresAt).getTime() - Date.now();
    if (Number.isNaN(ms)) return "resident";
    if (ms <= 0) return "resident, unloading…";
    const minutes = Math.round(ms / 60000);
    if (minutes < 1) return "resident, unloads in <1 min";
    return `resident, unloads in ~${minutes} min`;
  }

  function renderModelRow(m) {
    const row = document.createElement("div");
    row.className = "model-row";

    const id = document.createElement("span");
    id.className = "model-id";
    id.textContent = m.id;
    id.title = m.id;
    row.appendChild(id);

    const size = document.createElement("span");
    size.textContent = formatBytes(m.size_bytes);
    row.appendChild(size);

    const caps = document.createElement("span");
    caps.textContent = capabilitiesText(m);
    row.appendChild(caps);

    const resident = document.createElement("span");
    if (m.resident) {
      resident.className = "badge badge-ocr";
      resident.textContent = residentLabel(m.expires_at);
    } else {
      resident.textContent = "–";
    }
    row.appendChild(resident);

    const actions = document.createElement("div");
    actions.className = "job-actions";
    const del = document.createElement("button");
    del.className = "btn btn-danger-ghost";
    del.textContent = "🗑 Delete";
    del.addEventListener("click", () => {
      if (!confirm(`Delete ${m.id}? This removes it from Ollama.`)) return;
      del.disabled = true;
      fetch(`${root}api/settings/models/${encodeModelPath(m.id)}/delete`, {
        method: "POST",
        headers: { Accept: "application/json" },
      })
        .then((r) => r.json().then((d) => ({ ok: r.ok, d })))
        .then(({ ok, d }) => {
          if (!ok) {
            alert(d.error || "Delete failed.");
            del.disabled = false;
            return;
          }
          fetchModels();
        })
        .catch(() => {
          alert("Delete failed — network error.");
          del.disabled = false;
        });
    });
    actions.appendChild(del);
    row.appendChild(actions);
    return row;
  }

  function pullProgressLabel(p) {
    if (p.status === "queued") return "queued…";
    if (p.status === "done") return "done";
    if (p.status === "error") return p.error || "error";
    if (p.status === "cancelled") return "stopped";
    if (p.total) {
      const pct = Math.min(100, Math.round((p.completed / p.total) * 100));
      return `${p.message || "pulling"} — ${pct}%`;
    }
    return p.message || "pulling…";
  }

  function renderPullRow(model, p) {
    const row = document.createElement("div");
    row.className = "pull-row";
    row.dataset.model = model;

    const label = document.createElement("span");
    label.className = "pull-model";
    label.textContent = model;
    row.appendChild(label);

    const wrap = document.createElement("div");
    wrap.className = "job-pull-progress";
    const bar = document.createElement("div");
    bar.className = "bar";
    const fill = document.createElement("div");
    fill.className = "bar-fill";
    const pct = p.total ? Math.min(100, Math.round((p.completed / p.total) * 100)) : 0;
    fill.style.width = pct + "%";
    bar.appendChild(fill);
    wrap.appendChild(bar);
    const text = document.createElement("span");
    text.className = "bar-label";
    text.textContent = pullProgressLabel(p);
    wrap.appendChild(text);
    row.appendChild(wrap);

    if (p.status === "queued" || p.status === "running") {
      const stop = document.createElement("button");
      stop.className = "btn btn-danger-ghost";
      stop.textContent = "■ Stop";
      stop.addEventListener("click", () => {
        post(`${root}api/settings/models/${encodeModelPath(model)}/pull/stop`);
      });
      row.appendChild(stop);
    }
    return row;
  }

  function renderPulls() {
    pullRows.innerHTML = "";
    for (const [model, p] of Object.entries(activePulls)) {
      pullRows.appendChild(renderPullRow(model, p));
    }
  }

  function fetchModels() {
    fetch(data.modelsUrl)
      .then((r) => r.json())
      .then(({ models, error }) => {
        modelRows.innerHTML = "";
        if (error) {
          const p = document.createElement("p");
          p.className = "jobs-empty";
          p.textContent = error;
          modelRows.appendChild(p);
          return;
        }
        if (!models || !models.length) {
          const p = document.createElement("p");
          p.className = "jobs-empty";
          p.textContent = "No models installed.";
          modelRows.appendChild(p);
          return;
        }
        for (const m of models) modelRows.appendChild(renderModelRow(m));
      })
      .catch(() => {
        modelRows.innerHTML = '<p class="jobs-empty">Could not reach Ollama.</p>';
      });
  }
  fetchModels();

  document.getElementById("unload-now-btn").addEventListener("click", () => {
    post(data.unloadUrl).then((r) => r.json()).then((d) => {
      if (d.error) alert(d.error);
      fetchModels();
    });
  });

  const pullForm = document.getElementById("pull-form");
  pullForm.addEventListener("submit", (e) => {
    e.preventDefault();
    const input = document.getElementById("pull-input");
    const model = input.value.trim();
    if (!model) return;
    post(data.pullUrl, { model }).then((r) => r.json().then((d) => ({ ok: r.ok, d }))).then(({ ok, d }) => {
      if (!ok) {
        alert(d.error || "Could not start the pull.");
        return;
      }
      activePulls[model] = { status: "queued", completed: 0, total: 0, message: null, error: null };
      renderPulls();
      input.value = "";
    }).catch(() => alert("Could not start the pull — network error."));
  });

  // ----- live pull progress over the global jobs channel -----
  let es = null;

  function attachEventListeners(source) {
    source.addEventListener("snapshot", (e) => {
      const state = JSON.parse(e.data);
      // Reconcile, not just add (finding 4): a snapshot is the full
      // truth from the server, so anything this client still thinks is
      // active but the snapshot no longer lists as queued/running — or
      // doesn't mention at all, e.g. after a gunicorn restart wiped the
      // in-process pull registry — must be dropped locally too. Otherwise
      // a zombie "pulling… 42%" row can survive a reconnect forever.
      const seen = new Set();
      for (const p of state.pulls || []) {
        seen.add(p.model);
        if (p.status === "queued" || p.status === "running") {
          activePulls[p.model] = p;
        } else {
          delete activePulls[p.model];
        }
      }
      for (const model of Object.keys(activePulls)) {
        if (!seen.has(model)) delete activePulls[model];
      }
      renderPulls();
    });
    source.addEventListener("job_progress", (e) => {
      const d = JSON.parse(e.data);
      if (d.kind !== "pull") return;
      activePulls[d.id] = {
        status: d.status, completed: d.completed, total: d.total,
        message: d.status, error: d.error,
      };
      if (["done", "error", "cancelled"].includes(d.status)) {
        renderPulls();
        if (d.status === "done") fetchModels();
        setTimeout(() => {
          delete activePulls[d.id];
          renderPulls();
        }, 4000);
      } else {
        renderPulls();
      }
    });
  }

  function connectEvents() {
    es = new EventSource(data.eventsUrl);
    attachEventListeners(es);
  }

  connectEvents();

  // F10: don't hold this EventSource open forever in a background tab —
  // close it while hidden and reopen the moment the tab becomes visible
  // again; reopening itself re-triggers a fresh "snapshot" event from
  // the server (GET /jobs/events always sends one on subscribe), which
  // is this page's "resnapshot" — mirrors about.js's poll()/
  // visibilitychange pattern.
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) {
      if (es) { es.close(); es = null; }
    } else if (es === null) {
      connectEvents();
    }
  });

  // ----- Ollama section -----
  const ollamaForm = document.getElementById("ollama-form");
  const ollamaUrlInput = document.getElementById("ollama-url-input");
  const testBtn = document.getElementById("test-connection-btn");
  const testResult = document.getElementById("test-connection-result");

  testBtn.addEventListener("click", () => {
    testResult.textContent = "Testing…";
    fetch(data.testUrl, {
      method: "POST",
      headers: { "Content-Type": "application/json", Accept: "application/json" },
      body: JSON.stringify({ url: ollamaUrlInput.value.trim() }),
    })
      .then((r) => r.json())
      .then((d) => {
        testResult.textContent = d.ok ? `Connected — Ollama ${d.version}` : (d.error || "Connection failed.");
      })
      .catch(() => { testResult.textContent = "Connection failed — network error."; });
  });

  function saveSettings(form, payload, savedId) {
    return post(data.settingsUrl, payload).then((r) => r.json().then((d) => ({ ok: r.ok, d }))).then(({ ok, d }) => {
      if (!ok) {
        alert(d.error || "Could not save.");
        return;
      }
      const saved = document.getElementById(savedId);
      if (saved) {
        saved.classList.remove("hidden");
        setTimeout(() => saved.classList.add("hidden"), 2000);
      }
    }).catch(() => alert("Could not save — network error."));
  }

  ollamaForm.addEventListener("submit", (e) => {
    e.preventDefault();
    saveSettings(ollamaForm, { ollama_url: ollamaUrlInput.value.trim() }, "ollama-saved")
      .then(fetchModels);
  });

  // ----- Pages section -----
  const pagesForm = document.getElementById("pages-form");
  const defaultModelSelect = document.getElementById("default-model-select");
  fetch(data.ocrModelsUrl)
    .then((r) => r.json())
    .then(({ models }) => {
      const current = defaultModelSelect.dataset.current;
      defaultModelSelect.innerHTML = "";
      for (const m of models || []) {
        const opt = document.createElement("option");
        opt.value = m.id;
        opt.textContent = m.label;
        if (m.id === current) opt.selected = true;
        defaultModelSelect.appendChild(opt);
      }
    })
    .catch(() => {});

  pagesForm.addEventListener("submit", (e) => {
    e.preventDefault();
    saveSettings(pagesForm, {
      default_dpi: document.getElementById("default-dpi-select").value,
      default_model: defaultModelSelect.value,
    }, "pages-saved");
  });

  // ----- Language section -----
  const languageForm = document.getElementById("language-form");
  languageForm.addEventListener("submit", (e) => {
    e.preventDefault();
    const boxes = [...languageForm.querySelectorAll('input[name="tesseract_langs"]')];
    const checked = boxes.filter((el) => el.checked).map((el) => el.value);
    const payload = {
      default_output_language: document.getElementById("output-lang-input").value.trim(),
    };
    // Only send tesseract_langs when there is something meaningful to
    // send (finding 3) — an empty checkbox group (list-langs failed) or
    // "everything unchecked" must never send [] and 400 the whole form
    // unsavable; the server still 400s an *explicit* empty list sent by
    // any other caller.
    if (boxes.length && checked.length) {
      payload.tesseract_langs = checked;
    }
    saveSettings(languageForm, payload, "language-saved");
  });
})();
