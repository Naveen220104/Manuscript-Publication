(() => {
  const params = new URLSearchParams(window.location.search);
  const fileUrl = String(params.get("file") || "").trim();
  const startPage = Math.max(1, parseInt(params.get("page") || "1", 10) || 1);
  const toolbarMode = String(params.get("toolbar") || "full").trim().toLowerCase();
  const sidebarEnabled = String(params.get("sidebar") || "1").trim() !== "0";
  const chromeNone = String(params.get("chrome") || "").trim().toLowerCase() === "none";

  const appEl = document.getElementById("pdfViewerApp");
  const toolbarEl = document.getElementById("pdfToolbar");
  const sidebarEl = document.getElementById("pdfSidebar");
  const statusEl = document.getElementById("pdfStatus");
  const pagesEl = document.getElementById("pdfPages");
  const scrollEl = document.getElementById("pdfPagesScroll");
  const thumbsEl = document.getElementById("pdfThumbnails");
  const pageIndicatorEl = document.getElementById("pageIndicator");

  let pdfDoc = null;
  let scale = 1.1;
  let rotation = 0;
  let fitMode = "width";
  let currentPage = 1;
  let searchMatches = [];
  let searchIndex = -1;
  let renderObserver = null;
  let resizeTimer = null;
  const pageShells = [];
  const pageCache = new Map();
  const activeRenders = new Map(); // pageNumber -> { cancelled, task }

  if (!window.pdfjsLib) {
    setStatus("PDF.js failed to load.", true);
    return;
  }

  if (toolbarMode === "minimal") {
    toolbarEl?.classList.add("minimal");
  }
  if (!sidebarEnabled) {
    appEl?.classList.add("no-sidebar");
    sidebarEl?.setAttribute("hidden", "hidden");
  }
  if (chromeNone) {
    appEl?.classList.add("no-chrome");
  }

  pdfjsLib.GlobalWorkerOptions.workerSrc =
    "https://cdnjs.cloudflare.com/ajax/libs/pdf.js/3.11.174/pdf.worker.min.js";

  function setStatus(message, isError = false) {
    if (!statusEl) return;
    statusEl.textContent = message;
    statusEl.classList.toggle("is-error", Boolean(isError));
    statusEl.hidden = !message;
  }

  function updatePageIndicator() {
    if (!pageIndicatorEl || !pdfDoc) return;
    pageIndicatorEl.textContent = `Page ${currentPage} / ${pdfDoc.numPages}`;
  }

  function pageShell(pageNumber) {
    return pageShells[pageNumber - 1] || null;
  }

  function cancelPageRender(pageNumber) {
    const active = activeRenders.get(pageNumber);
    if (!active) return;
    active.cancelled = true;
    try {
      active.task?.cancel?.();
    } catch {
      // ignore
    }
    activeRenders.delete(pageNumber);
  }

  async function computeScale(page, viewportWidth) {
    const baseViewport = page.getViewport({ scale: 1, rotation });
    if (fitMode === "page") {
      const height = (scrollEl?.clientHeight || 800) - 48;
      return Math.min((viewportWidth - 32) / baseViewport.width, height / baseViewport.height);
    }
    return (viewportWidth - 48) / baseViewport.width;
  }

  async function renderPage(pageNumber, { force = false } = {}) {
    if (!pdfDoc) return;
    const shell = pageShell(pageNumber);
    if (!shell) return;

    const page = await pdfDoc.getPage(pageNumber);
    const viewportWidth = scrollEl?.clientWidth || shell.clientWidth || 900;
    const pageScale = fitMode === "custom" ? scale : await computeScale(page, viewportWidth);
    const cacheKey = `${pageNumber}:${pageScale.toFixed(4)}:${rotation}:${fitMode}`;
    if (!force && pageCache.has(cacheKey) && shell.querySelector("canvas")) {
      return;
    }

    cancelPageRender(pageNumber);
    const renderState = { cancelled: false, task: null };
    activeRenders.set(pageNumber, renderState);

    const viewport = page.getViewport({ scale: pageScale, rotation });
    shell.innerHTML = "";
    shell.style.width = `${viewport.width}px`;
    shell.style.height = `${viewport.height}px`;
    shell.style.setProperty("--scale-factor", String(pageScale));

    const canvas = document.createElement("canvas");
    const context = canvas.getContext("2d", { alpha: false });
    const outputScale = window.devicePixelRatio || 1;
    canvas.width = Math.floor(viewport.width * outputScale);
    canvas.height = Math.floor(viewport.height * outputScale);
    canvas.style.width = `${viewport.width}px`;
    canvas.style.height = `${viewport.height}px`;
    if (outputScale !== 1) {
      context.setTransform(outputScale, 0, 0, outputScale, 0, 0);
    }
    shell.appendChild(canvas);

    try {
      const task = page.render({ canvasContext: context, viewport });
      renderState.task = task;
      await task.promise;
    } catch (error) {
      if (renderState.cancelled || /cancel/i.test(String(error?.message || ""))) {
        return;
      }
      throw error;
    }
    if (renderState.cancelled) return;

    const textLayer = document.createElement("div");
    textLayer.className = "textLayer";
    textLayer.style.setProperty("--scale-factor", String(pageScale));
    shell.appendChild(textLayer);
    try {
      const textContent = await page.getTextContent();
      if (renderState.cancelled) return;
      const renderText =
        pdfjsLib.renderTextLayer?.({
          textContentSource: textContent,
          container: textLayer,
          viewport,
          textDivs: [],
        }) || null;
      if (renderText?.promise) {
        await renderText.promise;
      }
    } catch (error) {
      // Text layer is optional for viewing; never block page paint.
      console.warn("[pdf-viewer] text layer skipped:", error?.message || error);
    }

    if (renderState.cancelled) return;
    pageCache.set(cacheKey, true);
    activeRenders.delete(pageNumber);
    renderThumbnail(pageNumber, page, pageScale).catch(() => null);
  }

  async function renderThumbnail(pageNumber, page, pageScale) {
    const button = thumbsEl?.querySelector(`[data-page="${pageNumber}"]`);
    if (!button || button.dataset.rendered === "1") return;
    const canvas = button.querySelector("canvas");
    if (!canvas) return;
    const thumbScale = 0.18;
    const viewport = page.getViewport({ scale: thumbScale, rotation });
    canvas.width = viewport.width;
    canvas.height = viewport.height;
    try {
      await page.render({ canvasContext: canvas.getContext("2d"), viewport }).promise;
      button.dataset.rendered = "1";
    } catch {
      // ignore thumb failures
    }
  }

  function buildPageShells() {
    pagesEl.innerHTML = "";
    if (thumbsEl) thumbsEl.innerHTML = "";
    pageShells.length = 0;
    pageCache.clear();
    for (let pageNumber = 1; pageNumber <= pdfDoc.numPages; pageNumber += 1) {
      const shell = document.createElement("div");
      shell.className = "pdf-page-shell";
      shell.dataset.pageNumber = String(pageNumber);
      shell.id = `pdf-page-${pageNumber}`;
      // Placeholder height keeps scroll smooth before paint.
      shell.style.minHeight = "1100px";
      pagesEl.appendChild(shell);
      pageShells.push(shell);

      if (thumbsEl) {
        const thumb = document.createElement("button");
        thumb.type = "button";
        thumb.className = "pdf-thumb";
        thumb.dataset.page = String(pageNumber);
        thumb.innerHTML = `<canvas aria-hidden="true"></canvas><div class="pdf-thumb-label">${pageNumber}</div>`;
        thumb.addEventListener("click", () => scrollToPage(pageNumber));
        thumbsEl.appendChild(thumb);
      }
    }
  }

  function scrollToPage(pageNumber, offsetY = 0) {
    if (!pdfDoc) return;
    const safePage = Math.max(1, Math.min(pdfDoc.numPages, Number(pageNumber) || 1));
    const shell = pageShell(safePage);
    if (!shell) return;
    // Prefer scrollTop over scrollIntoView — more reliable with placeholder page heights.
    const top = Math.max(0, shell.offsetTop + Number(offsetY || 0) - 12);
    scrollEl.scrollTo({ top, behavior: "smooth" });
    currentPage = safePage;
    updatePageIndicator();
    markActiveThumb();
    renderPage(safePage, { force: true }).catch(() => null);
  }

  async function findAndScrollToText(query, preferredPage = 0) {
    const needle = String(query || "").replace(/\s+/g, " ").trim();
    if (!pdfDoc || needle.length < 4) return false;
    const lowered = needle.toLowerCase();
    const samples = [
      lowered.slice(0, Math.min(96, lowered.length)),
      lowered.slice(0, Math.min(48, lowered.length)),
      lowered.slice(0, Math.min(24, lowered.length)),
      lowered.slice(0, Math.min(12, lowered.length)),
    ].filter((sample, index, all) => sample.length >= 4 && all.indexOf(sample) === index);
    const maxPages = pdfDoc.numPages;
    const start = Math.max(1, Math.min(maxPages, Number(preferredPage) || currentPage || 1));
    // Search outward from the estimated page first for snappier, more accurate jumps.
    const order = [];
    for (let distance = 0; distance < maxPages; distance += 1) {
      const ahead = start + distance;
      const behind = start - distance;
      if (ahead >= 1 && ahead <= maxPages && !order.includes(ahead)) order.push(ahead);
      if (distance > 0 && behind >= 1 && behind <= maxPages && !order.includes(behind)) order.push(behind);
    }
    for (const pageNumber of order) {
      try {
        const page = await pdfDoc.getPage(pageNumber);
        const textContent = await page.getTextContent();
        const items = textContent.items || [];
        const text = items.map((item) => item.str).join(" ").replace(/\s+/g, " ").toLowerCase();
        const matchedSample = samples.find((sample) => text.includes(sample));
        if (!matchedSample) continue;

        await renderPage(pageNumber, { force: true }).catch(() => null);
        const shell = pageShell(pageNumber);
        let offsetY = 0;
        const textLayer = shell?.querySelector(".textLayer");
        if (textLayer) {
          const probe = matchedSample.slice(0, Math.min(24, matchedSample.length));
          const matchSpan = Array.from(textLayer.querySelectorAll("span")).find((span) =>
            String(span.textContent || "")
              .replace(/\s+/g, " ")
              .trim()
              .toLowerCase()
              .includes(probe)
          );
          if (matchSpan) {
            offsetY = Math.max(0, matchSpan.offsetTop || 0);
          }
        }
        if (!offsetY && items.length) {
          const viewportWidth = scrollEl?.clientWidth || shell?.clientWidth || 900;
          const pageScale = fitMode === "custom" ? scale : await computeScale(page, viewportWidth);
          const viewport = page.getViewport({ scale: pageScale, rotation });
          let haystack = "";
          for (const item of items) {
            const chunk = String(item.str || "");
            haystack = `${haystack}${haystack && chunk ? " " : ""}${chunk}`.replace(/\s+/g, " ");
            if (haystack.toLowerCase().includes(matchedSample) && Array.isArray(item.transform)) {
              const y = Number(item.transform[5] || 0);
              offsetY = Math.max(0, viewport.height - y - 8);
              break;
            }
          }
        }

        scrollToPage(pageNumber, offsetY);
        setStatus(`Jumped to page ${pageNumber}.`);
        window.setTimeout(() => setStatus(""), 1500);
        return true;
      } catch {
        // continue
      }
    }
    return false;
  }

  function markActiveThumb() {
    thumbsEl?.querySelectorAll(".pdf-thumb").forEach((node) => {
      node.classList.toggle("is-active", Number(node.dataset.page) === currentPage);
    });
  }

  function observePages() {
    if (renderObserver) renderObserver.disconnect();
    renderObserver = new IntersectionObserver(
      (entries) => {
        entries.forEach((entry) => {
          if (!entry.isIntersecting) return;
          const pageNumber = Number(entry.target.dataset.pageNumber || 0);
          if (pageNumber > 0) {
            renderPage(pageNumber).catch(() => null);
          }
        });
      },
      { root: scrollEl, rootMargin: "400px 0px", threshold: 0.01 }
    );
    pageShells.forEach((shell) => renderObserver.observe(shell));
  }

  function updateCurrentPageFromScroll() {
    const scrollTop = scrollEl.scrollTop;
    let closest = 1;
    let closestDistance = Number.POSITIVE_INFINITY;
    pageShells.forEach((shell, index) => {
      const distance = Math.abs(shell.offsetTop - scrollTop - 24);
      if (distance < closestDistance) {
        closestDistance = distance;
        closest = index + 1;
      }
    });
    if (closest !== currentPage) {
      currentPage = closest;
      updatePageIndicator();
      markActiveThumb();
      window.parent?.postMessage(
        { type: "gxp-pdf-page", page: currentPage, pages: pdfDoc?.numPages || 0 },
        "*"
      );
    }
  }

  async function rerenderVisiblePages() {
    pageCache.clear();
    thumbsEl?.querySelectorAll(".pdf-thumb").forEach((node) => {
      node.dataset.rendered = "0";
    });
    // Only re-render nearby pages — never all 144 at once.
    const start = Math.max(1, currentPage - 1);
    const end = Math.min(pdfDoc.numPages, currentPage + 2);
    for (let pageNumber = start; pageNumber <= end; pageNumber += 1) {
      await renderPage(pageNumber, { force: true });
    }
  }

  async function runSearch(query) {
    searchMatches = [];
    searchIndex = -1;
    if (!pdfDoc || !query.trim()) {
      clearSearchHighlights();
      return;
    }
    setStatus("Searching…");
    for (let pageNumber = 1; pageNumber <= pdfDoc.numPages; pageNumber += 1) {
      const page = await pdfDoc.getPage(pageNumber);
      const textContent = await page.getTextContent();
      const text = textContent.items.map((item) => item.str).join(" ");
      let start = 0;
      const needle = query.toLowerCase();
      const haystack = text.toLowerCase();
      while (start < haystack.length) {
        const index = haystack.indexOf(needle, start);
        if (index < 0) break;
        searchMatches.push({ pageNumber, index });
        start = index + needle.length;
      }
    }
    if (searchMatches.length) {
      searchIndex = 0;
      await goToSearchMatch(searchIndex);
      setStatus(`${searchMatches.length} match${searchMatches.length === 1 ? "" : "es"} found.`);
    } else {
      setStatus("No matches found.");
    }
  }

  function clearSearchHighlights() {
    pagesEl.querySelectorAll(".textLayer .highlight").forEach((node) => node.classList.remove("highlight"));
  }

  async function goToSearchMatch(index) {
    const match = searchMatches[index];
    if (!match) return;
    scrollToPage(match.pageNumber);
  }

  function bindToolbar() {
    document.getElementById("btnZoomIn")?.addEventListener("click", async () => {
      fitMode = "custom";
      scale = Math.min(scale + 0.15, 3);
      await rerenderVisiblePages();
    });
    document.getElementById("btnZoomOut")?.addEventListener("click", async () => {
      fitMode = "custom";
      scale = Math.max(scale - 0.15, 0.4);
      await rerenderVisiblePages();
    });
    document.getElementById("btnFitWidth")?.addEventListener("click", async () => {
      fitMode = "width";
      await rerenderVisiblePages();
    });
    document.getElementById("btnFitPage")?.addEventListener("click", async () => {
      fitMode = "page";
      await rerenderVisiblePages();
    });
    document.getElementById("btnRotate")?.addEventListener("click", async () => {
      rotation = (rotation + 90) % 360;
      await rerenderVisiblePages();
    });
    document.getElementById("btnDownload")?.addEventListener("click", () => {
      if (!fileUrl) return;
      const anchor = document.createElement("a");
      anchor.href = fileUrl;
      anchor.download = "";
      anchor.rel = "noopener";
      anchor.click();
    });
    document.getElementById("btnPrint")?.addEventListener("click", () => {
      if (!fileUrl) return;
      const frame = document.createElement("iframe");
      frame.style.display = "none";
      frame.src = fileUrl;
      document.body.appendChild(frame);
      frame.onload = () => {
        frame.contentWindow?.focus();
        frame.contentWindow?.print();
        window.setTimeout(() => frame.remove(), 1000);
      };
    });
    document.getElementById("searchInput")?.addEventListener("keydown", (event) => {
      if (event.key === "Enter") {
        runSearch(event.currentTarget.value || "");
      }
    });
    document.getElementById("btnSearchNext")?.addEventListener("click", async () => {
      if (!searchMatches.length) return;
      searchIndex = (searchIndex + 1) % searchMatches.length;
      await goToSearchMatch(searchIndex);
    });
    document.getElementById("btnSearchPrev")?.addEventListener("click", async () => {
      if (!searchMatches.length) return;
      searchIndex = (searchIndex - 1 + searchMatches.length) % searchMatches.length;
      await goToSearchMatch(searchIndex);
    });
    scrollEl?.addEventListener("scroll", () => {
      window.requestAnimationFrame(updateCurrentPageFromScroll);
    });
    window.addEventListener("resize", () => {
      if (fitMode === "custom") return;
      window.clearTimeout(resizeTimer);
      resizeTimer = window.setTimeout(() => {
        rerenderVisiblePages().catch(() => null);
      }, 180);
    });
  }

  async function bootstrap() {
    bindToolbar();
    if (!fileUrl) {
      setStatus("PDF file URL is missing.", true);
      window.parent?.postMessage({ type: "gxp-pdf-error", message: "PDF file URL is missing." }, "*");
      return;
    }
    setStatus("Loading PDF…");
    try {
      pdfDoc = await pdfjsLib.getDocument({
        url: fileUrl,
        withCredentials: true,
        disableStream: false,
        disableAutoFetch: false,
        rangeChunkSize: 65536,
      }).promise;
      buildPageShells();
      updatePageIndicator();
      observePages();
      setStatus("");
      await renderPage(1, { force: true });
      // Ignore out-of-range start pages (DOCX page breaks often exceed real PDF length).
      if (startPage > 1 && startPage <= pdfDoc.numPages) {
        scrollToPage(startPage);
      }
      window.parent?.postMessage({ type: "gxp-pdf-ready", pages: pdfDoc.numPages }, "*");
    } catch (error) {
      console.error("[pdf-viewer] load failed:", error);
      const raw = String(error?.message || "Could not load PDF.");
      const message = /Unexpected server response \(202\)/i.test(raw)
        ? "PDF is still being generated. The workspace will retry automatically…"
        : raw;
      setStatus(message, true);
      window.parent?.postMessage({ type: "gxp-pdf-error", message }, "*");
    }
  }

  window.addEventListener("message", (event) => {
    const data = event.data || {};
    if (data.type === "gxp-pdf-scroll") {
      const pageNumber = Math.max(1, parseInt(String(data.page || "1"), 10) || 1);
      if (pdfDoc && pageNumber > pdfDoc.numPages) return;
      scrollToPage(pageNumber);
      return;
    }
    if (data.type === "gxp-pdf-find") {
      const query = String(data.query || data.text || "").trim();
      const fallbackPage = Number(data.page || 0) || 0;
      findAndScrollToText(query, fallbackPage).then((found) => {
        if (!found && fallbackPage > 0 && fallbackPage <= (pdfDoc?.numPages || 0)) {
          scrollToPage(fallbackPage);
        } else if (!found && fallbackPage > (pdfDoc?.numPages || 0) && fallbackPage > 0) {
          // Oversized DOCX page — stay put rather than jumping to the last page.
        }
      });
    }
  });

  bootstrap();
})();
