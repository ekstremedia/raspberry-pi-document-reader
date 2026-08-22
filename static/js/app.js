// Index page: model list, drag-and-drop upload with progress, live badges.
(function () {
  "use strict";
  const root = document.body.dataset.root; // ends with "/"

  // ----- model dropdown -----
  const modelSelect = document.getElementById("model-select");
  fetch(root + "api/models")
    .then((r) => r.json())
    .then(({ models }) => {
      modelSelect.innerHTML = "";
      if (!models.length) {
        modelSelect.innerHTML = "<option value=''>no models found</option>";
        return;
      }
      for (const m of models) {
        const opt = document.createElement("option");
        opt.value = m.id;
        opt.textContent = m.label;
        if (m.default) opt.selected = true;
        modelSelect.appendChild(opt);
      }
    })
    .catch(() => { modelSelect.innerHTML = "<option value=''>Ollama unreachable</option>"; });

  // ----- upload -----
  const form = document.getElementById("upload-form");
  const dropzone = document.getElementById("dropzone");
  const fileInput = document.getElementById("file-input");
  const browseBtn = document.getElementById("browse-btn");
  const progressWrap = document.getElementById("upload-progress");
  const barFill = document.getElementById("upload-bar-fill");
  const barLabel = document.getElementById("upload-bar-label");

  browseBtn.addEventListener("click", (e) => { e.stopPropagation(); fileInput.click(); });
  dropzone.addEventListener("click", () => fileInput.click());
  dropzone.addEventListener("keydown", (e) => {
    if (e.key === "Enter" || e.key === " ") fileInput.click();
  });
  fileInput.addEventListener("change", () => {
    if (fileInput.files.length) uploadFile(fileInput.files[0]);
  });
  ["dragenter", "dragover"].forEach((ev) =>
    dropzone.addEventListener(ev, (e) => {
      e.preventDefault();
      dropzone.classList.add("dragover");
    })
  );
  ["dragleave", "drop"].forEach((ev) =>
    dropzone.addEventListener(ev, (e) => {
      e.preventDefault();
      dropzone.classList.remove("dragover");
    })
  );
  dropzone.addEventListener("drop", (e) => {
    if (e.dataTransfer.files.length) uploadFile(e.dataTransfer.files[0]);
  });

  function uploadFile(file) {
    const data = new FormData();
    data.append("file", file);
    data.append("model", modelSelect.value);
    data.append("dpi", document.getElementById("dpi-select").value);

    progressWrap.classList.remove("hidden");
    const xhr = new XMLHttpRequest();
    xhr.open("POST", form.action);
    xhr.setRequestHeader("Accept", "application/json");
    xhr.upload.onprogress = (e) => {
      if (!e.lengthComputable) return;
      const pct = Math.round((e.loaded / e.total) * 100);
      barFill.style.width = pct + "%";
      barLabel.textContent = "Uploading… " + pct + "%";
    };
    barLabel.classList.remove("error");
    xhr.onload = () => {
      if (xhr.status >= 200 && xhr.status < 300) {
        barLabel.textContent = "Uploaded — starting OCR…";
        const { url } = JSON.parse(xhr.responseText);
        window.location.href = url;
      } else {
        let msg = "Upload failed (" + xhr.status + ")";
        try {
          const d = JSON.parse(xhr.responseText);
          if (d.error) msg = d.error;
        } catch (_) {}
        barLabel.textContent = msg;
        barLabel.classList.add("error");
        barFill.style.width = "0%";
      }
    };
    xhr.onerror = () => {
      barLabel.textContent = "Upload failed — network error.";
      barLabel.classList.add("error");
    };
    xhr.send(data);
  }

  // ----- per-row delete -----
  const rows = document.getElementById("doc-rows");
  rows.addEventListener("click", (e) => {
    const btn = e.target.closest('[data-role="delete"]');
    if (!btn) return;
    e.preventDefault();
    e.stopPropagation();
    const row = btn.closest(".doc-row");
    if (!confirm("Delete this document and its results?")) return;
    fetch(row.dataset.deleteUrl, {
      method: "POST",
      headers: { Accept: "application/json" },
    })
      .then((r) => {
        if (r.ok) row.remove();
        else alert("Delete failed (" + r.status + ")");
      })
      .catch(() => alert("Delete failed — network error."));
  });

  // ----- live badge refresh (only while something is active) -----
  function anyActive() {
    return [...rows.querySelectorAll(".badge")].some((b) =>
      /queued|rendering|ocr/.test(b.textContent)
    );
  }
  let failures = 0;
  function refresh() {
    fetch(root + "api/docs")
      .then((r) => r.json())
      .then(({ documents }) => {
        failures = 0;
        for (const d of documents) {
          const row = rows.querySelector(`.doc-row[data-id="${d.id}"]`);
          if (!row) continue;
          const badge = row.querySelector('[data-role="badge"]');
          badge.textContent = d.status;
          badge.className = "badge badge-" + d.status;
          const pages = row.querySelector('[data-role="pages"]');
          if (d.page_count) pages.textContent = `${d.pages_done}/${d.page_count} pages`;
        }
        if (anyActive()) setTimeout(refresh, 3000);
      })
      .catch(() => {
        // Give up rather than polling a dead server forever.
        failures += 1;
        if (failures < 5 && anyActive()) setTimeout(refresh, 6000);
      });
  }
  if (rows && anyActive()) setTimeout(refresh, 3000);
})();
