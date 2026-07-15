(() => {
  const stageWrap = document.getElementById("wordViewerStageWrap");
  const stage = document.getElementById("wordViewerStage");
  const indicator = document.getElementById("wordPageIndicator");
  const statusEl = document.getElementById("wordViewerStatus");
  let zoom = 1;
  let imageObserver = null;

  function setStatus(message, isError = false) {
    if (!statusEl) return;
    statusEl.textContent = message || "";
    statusEl.hidden = !message;
    statusEl.classList.toggle("is-error", Boolean(isError));
  }

  function pages() {
    return [...document.querySelectorAll(".word-page-sheet")];
  }

  function applyZoom() {
    if (!stage) return;
    stage.style.transform = `scale(${zoom})`;
    stage.style.width = zoom === 1 ? "" : `${100 / zoom}%`;
  }

  function updatePageIndicator() {
    if (!indicator || !stageWrap) return;
    const sheets = pages();
    if (!sheets.length) {
      indicator.textContent = "Page 0 / 0";
      return;
    }
    const midpoint = stageWrap.scrollTop + stageWrap.clientHeight * 0.35;
    let current = 1;
    let closest = Number.POSITIVE_INFINITY;
    sheets.forEach((sheet, index) => {
      const distance = Math.abs(sheet.offsetTop - midpoint);
      if (distance < closest) {
        closest = distance;
        current = index + 1;
      }
    });
    indicator.textContent = `Page ${current} / ${sheets.length}`;
  }

  function loadLazyImage(image) {
    const src = String(image.dataset.src || "").trim();
    if (!src || image.getAttribute("src")) return;
    image.src = src;
  }

  function observeLazyImages() {
    const images = [...document.querySelectorAll(".word-page-sheet img[data-src]:not([src])")];
    if (!images.length) return;
    if (!stageWrap || typeof IntersectionObserver === "undefined") {
      images.forEach(loadLazyImage);
      return;
    }
    if (imageObserver) imageObserver.disconnect();
    imageObserver = new IntersectionObserver(
      (entries) => {
        entries.forEach((entry) => {
          if (!entry.isIntersecting) return;
          loadLazyImage(entry.target);
          imageObserver.unobserve(entry.target);
        });
      },
      { root: stageWrap, rootMargin: "320px 0px" }
    );
    images.forEach((image) => imageObserver.observe(image));
  }

  function bindToolbar() {
    document.getElementById("btnWordZoomIn")?.addEventListener("click", () => {
      zoom = Math.min(zoom + 0.1, 2);
      applyZoom();
      updatePageIndicator();
    });
    document.getElementById("btnWordZoomOut")?.addEventListener("click", () => {
      zoom = Math.max(zoom - 0.1, 0.5);
      applyZoom();
      updatePageIndicator();
    });
    document.getElementById("btnWordFitWidth")?.addEventListener("click", () => {
      zoom = 1;
      applyZoom();
      stageWrap?.scrollTo({ top: 0, behavior: "smooth" });
      updatePageIndicator();
    });
    stageWrap?.addEventListener("scroll", () => window.requestAnimationFrame(updatePageIndicator));
    window.addEventListener("resize", () => {
      applyZoom();
      updatePageIndicator();
    });
  }

  function ensurePageSheets() {
    const existing = pages();
    if (existing.length) return;
    const legacy = document.getElementById("previewPaper");
    if (!legacy) return;
    const sheet = document.createElement("section");
    sheet.className = "word-page-sheet";
    sheet.dataset.pageNumber = "1";
    const content = document.createElement("div");
    content.className = "word-page-content";
    content.innerHTML = legacy.innerHTML;
    sheet.appendChild(content);
    legacy.replaceWith(sheet);
  }

  function bootstrap() {
    bindToolbar();
    ensurePageSheets();
    applyZoom();
    observeLazyImages();
    updatePageIndicator();
    setStatus("");
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", bootstrap);
  } else {
    bootstrap();
  }
})();
