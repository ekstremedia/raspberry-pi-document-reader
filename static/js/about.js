// About page: polls /api/system every ~5s and renders a screenfetch-style
// two-column card. Polling, not SSE — this data is cheap and stateless.
(function () {
  "use strict";
  const data = document.getElementById("about-data").dataset;

  function formatBytes(n) {
    if (n === null || n === undefined) return "–";
    const units = ["B", "KB", "MB", "GB", "TB"];
    let size = n;
    let i = 0;
    while (size >= 1024 && i < units.length - 1) {
      size /= 1024;
      i++;
    }
    return i === 0 ? `${size.toFixed(0)} ${units[i]}` : `${size.toFixed(1)} ${units[i]}`;
  }

  function formatUptime(seconds) {
    if (seconds === null || seconds === undefined) return "–";
    const days = Math.floor(seconds / 86400);
    const hours = Math.floor((seconds % 86400) / 3600);
    const minutes = Math.floor((seconds % 3600) / 60);
    const bits = [];
    if (days) bits.push(`${days}d`);
    if (hours || days) bits.push(`${hours}h`);
    bits.push(`${minutes}m`);
    return bits.join(" ");
  }

  function row(dl, label, value) {
    const dt = document.createElement("dt");
    dt.textContent = label;
    const dd = document.createElement("dd");
    dd.textContent = value === null || value === undefined || value === "" ? "–" : value;
    dl.appendChild(dt);
    dl.appendChild(dd);
  }

  const systemEl = document.getElementById("about-system");
  const resourcesEl = document.getElementById("about-resources");
  const healthEl = document.getElementById("about-health");
  const servicesEl = document.getElementById("about-services");

  function render(d) {
    systemEl.innerHTML = "";
    row(systemEl, "Model", d.pi_model);
    row(systemEl, "Hostname", d.hostname);
    row(systemEl, "OS", d.os_release);
    row(systemEl, "Kernel", d.kernel);
    row(systemEl, "CPU", d.cpu_model ? `${d.cpu_model} (${d.cpu_count} cores)` : `${d.cpu_count} cores`);
    row(systemEl, "Load average", d.load_average ? d.load_average.map((n) => n.toFixed(2)).join(", ") : "–");
    row(systemEl, "Uptime", formatUptime(d.uptime_seconds));
    row(systemEl, "Git revision", d.git_revision);

    resourcesEl.innerHTML = "";
    const mem = d.memory || {};
    row(resourcesEl, "RAM", mem.total_mb ? `${mem.used_mb} / ${mem.total_mb} MB used (${mem.available_mb} MB available)` : "–");
    row(resourcesEl, "Swap / zram", mem.swap_total_mb ? `${mem.swap_used_mb} / ${mem.swap_total_mb} MB used` : "none");
    const root = d.disk_root;
    row(resourcesEl, "Disk (/)", root ? `${formatBytes(root.used_bytes)} / ${formatBytes(root.total_bytes)} used` : "–");
    const storage = d.disk_storage;
    // F6: storage/'s own content size (recursive, actual bytes on
    // disk), distinct from "Disk (/)" above — the root filesystem's
    // whole-disk used/free, which storage/ shares with everything else.
    row(resourcesEl, "Disk (storage/)", storage ? `${formatBytes(storage.content_bytes)} used` : "–");

    healthEl.innerHTML = "";
    row(healthEl, "SoC temperature", d.temperature_c !== null && d.temperature_c !== undefined ? `${d.temperature_c} °C` : "unavailable");
    if (d.throttle_flags === null) {
      row(healthEl, "Throttle flags", "vcgencmd unavailable");
    } else {
      row(healthEl, "Throttle flags", d.throttle_flags.length ? d.throttle_flags.join(", ") : "none");
    }
    const gun = d.gunicorn || {};
    row(healthEl, "gunicorn PID", gun.pid);
    row(healthEl, "gunicorn threads", gun.threads);

    servicesEl.innerHTML = "";
    const ollama = d.ollama || {};
    row(servicesEl, "Ollama version", ollama.version || "unreachable");
    const resident = ollama.resident || [];
    row(servicesEl, "Resident models", resident.length
      ? resident.map((m) => `${m.model} (${m.size_mb} MB)`).join(", ")
      : "none");
    row(servicesEl, "Tesseract", d.tesseract_version || "unavailable");
  }

  // finding 15: stop polling while the tab is hidden (nothing is
  // looking at it) and resume — with an immediate refresh, not a stale
  // wait for the next 5s tick — the moment it becomes visible again.
  let timerId = null;
  let inFlight = false;

  function poll() {
    if (inFlight) return;
    inFlight = true;
    fetch(data.systemUrl)
      .then((r) => r.json())
      .then(render)
      .catch(() => {})
      .finally(() => {
        inFlight = false;
        timerId = document.hidden ? null : setTimeout(poll, 5000);
      });
  }

  document.addEventListener("visibilitychange", () => {
    if (!document.hidden && timerId === null && !inFlight) poll();
  });

  poll();
})();
