// Fullscreen page viewer: navigation, zoom/pan, side-by-side text.
// Exposes window.PageViewer; document.js wires it to the thumbnail grid.
(function () {
  "use strict";

  const viewer = document.getElementById("viewer");
  if (!viewer) return;

  const img = document.getElementById("viewer-img");
  const stage = document.getElementById("viewer-stage");
  const counter = document.getElementById("viewer-counter");
  const textPane = document.getElementById("viewer-textpane");
  const zoomLabel = document.getElementById("viewer-zoom-reset");

  let pageUrl = "";
  let textUrl = "";
  let total = 0;
  let current = 1;
  let scale = 1;
  let tx = 0, ty = 0;
  let textVisible = false;

  function applyTransform() {
    img.style.transform = `translate(${tx}px, ${ty}px) scale(${scale})`;
    zoomLabel.textContent = Math.round(scale * 100) + "%";
  }

  function setZoom(next) {
    scale = Math.min(6, Math.max(0.25, next));
    if (scale === 1) { tx = 0; ty = 0; }
    applyTransform();
  }

  function show(page) {
    current = Math.min(total, Math.max(1, page));
    img.src = pageUrl(current);
    counter.textContent = current + " / " + total;
    document.getElementById("viewer-prev").disabled = current <= 1;
    document.getElementById("viewer-next").disabled = current >= total;
    setZoom(1);
    if (textVisible) loadText();
  }

  function loadText() {
    textPane.textContent = "Loading…";
    fetch(textUrl(current))
      .then((r) => r.json())
      .then((d) => {
        textPane.textContent = d.text ||
          (d.status === "empty" ? "(blank page)" : "(no text yet — OCR pending)");
      })
      .catch(() => { textPane.textContent = "(could not load text)"; });
  }

  function open(page, opts) {
    pageUrl = opts.pageUrl;
    textUrl = opts.textUrl;
    total = opts.total;
    viewer.classList.remove("hidden");
    document.body.style.overflow = "hidden";
    show(page);
  }

  function close() {
    viewer.classList.add("hidden");
    document.body.style.overflow = "";
  }

  document.getElementById("viewer-close").addEventListener("click", close);
  document.getElementById("viewer-prev").addEventListener("click", () => show(current - 1));
  document.getElementById("viewer-next").addEventListener("click", () => show(current + 1));
  document.getElementById("viewer-zoom-in").addEventListener("click", () => setZoom(scale * 1.25));
  document.getElementById("viewer-zoom-out").addEventListener("click", () => setZoom(scale / 1.25));
  zoomLabel.addEventListener("click", () => setZoom(1));
  document.getElementById("viewer-text-toggle").addEventListener("click", () => {
    textVisible = !textVisible;
    textPane.classList.toggle("hidden", !textVisible);
    if (textVisible) loadText();
  });

  document.addEventListener("keydown", (e) => {
    if (viewer.classList.contains("hidden")) return;
    if (e.key === "Escape") close();
    else if (e.key === "ArrowLeft") show(current - 1);
    else if (e.key === "ArrowRight") show(current + 1);
    else if (e.key === "+" || e.key === "=") setZoom(scale * 1.25);
    else if (e.key === "-") setZoom(scale / 1.25);
    else if (e.key === "0") setZoom(1);
  });

  stage.addEventListener("wheel", (e) => {
    if (!e.ctrlKey) return;
    e.preventDefault();
    setZoom(scale * (e.deltaY < 0 ? 1.15 : 1 / 1.15));
  }, { passive: false });

  let panning = false, panned = false, startX = 0, startY = 0;
  stage.addEventListener("pointerdown", (e) => {
    if (scale <= 1) return;
    panning = true;
    panned = false;
    stage.classList.add("panning");
    startX = e.clientX - tx;
    startY = e.clientY - ty;
    stage.setPointerCapture(e.pointerId);
  });
  stage.addEventListener("pointermove", (e) => {
    if (!panning) return;
    panned = true;
    tx = e.clientX - startX;
    ty = e.clientY - startY;
    applyTransform();
  });
  // pointercancel fires when the browser takes the pointer away; without
  // this the image keeps following the cursor after the gesture ends.
  const endPan = () => {
    panning = false;
    stage.classList.remove("panning");
  };
  stage.addEventListener("pointerup", endPan);
  stage.addEventListener("pointercancel", endPan);

  // Click on the backdrop (outside the page image / text pane) closes the
  // viewer — but not the click that ends a pan drag.
  document.getElementById("viewer-body").addEventListener("click", (e) => {
    if (panned) { panned = false; return; }
    if (e.target === stage || e.target.id === "viewer-body") close();
  });

  window.PageViewer = { open, close };
})();
