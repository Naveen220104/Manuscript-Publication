(() => {
  const params = new URLSearchParams(window.location.search);
  const sessionId = params.get("session_id") || "";
  const embeddedMode = document.documentElement.dataset.embedded === "true";
  // Mounted behind backend: /optimizer/... or nginx /api/optimizer/...
  // Standalone document_optimizer process: page is /static/..., routes are /rewrite/...
  const OPTIMIZER_API_BASE = (() => {
    const path = String(window.location.pathname || "");
    if (path.startsWith("/api/optimizer")) return "/api/optimizer";
    if (path.startsWith("/optimizer")) return "/optimizer";
    return "";
  })();
  const optimizerApiPath = (path) => `${OPTIMIZER_API_BASE}${path}`;
  console.info(
    "[rewrite-workspace] API base=%s analyze example=%s",
    OPTIMIZER_API_BASE || "(root)",
    optimizerApiPath(`/rewrite/session/${sessionId || "{session_id}"}/section/analyze`)
  );
  const optimizerStaticPath = (relativePath) =>
    `${OPTIMIZER_API_BASE}/static/${String(relativePath || "").replace(/^\/+/, "")}`;
  const optimizerAssetPath = (url) => {
    const value = String(url || "").trim();
    if (!value) return "";
    if (value.startsWith("/api/optimizer/")) {
      return value;
    }
    if (value.startsWith("/optimizer/")) {
      return `${OPTIMIZER_API_BASE}${value.slice("/optimizer".length)}`;
    }
    if (value.startsWith("/rewrite/")) {
      return optimizerApiPath(value);
    }
    return value;
  };

  function buildPdfViewerUrl(
    pdfUrl,
    { page = null, minimalToolbar = false, hideSidebar = false, chromeNone = false } = {}
  ) {
    const fileUrl = optimizerAssetPath(
      `${pdfUrl}${pdfUrl.includes("?") ? "&" : "?"}inline=1&t=${Date.now()}`
    );
    const params = new URLSearchParams();
    params.set("file", fileUrl);
    if (page) params.set("page", String(page));
    if (minimalToolbar) params.set("toolbar", "minimal");
    if (hideSidebar) params.set("sidebar", "0");
    if (chromeNone) params.set("chrome", "none");
    params.set("t", String(Date.now()));
    return `${optimizerStaticPath("viewers/pdf_viewer.html")}?${params.toString()}`;
  }

  function filenameFromContentDisposition(headerValue, fallbackName) {
    const value = String(headerValue || "");
    const match = /filename\*=UTF-8''([^;]+)|filename="?([^";]+)"?/i.exec(value);
    const raw = decodeURIComponent(match?.[1] || match?.[2] || fallbackName || "download");
    return raw.replace(/[\\/:*?"<>|]+/g, "_");
  }

  async function downloadOptimizerFile(url, fallbackFilename, { logLabel = "download" } = {}) {
    const resolvedUrl = optimizerAssetPath(url);
    if (!resolvedUrl) {
      throw new Error("Download URL is missing.");
    }
    const downloadUrl = `${resolvedUrl}${resolvedUrl.includes("?") ? "&" : "?"}download_ts=${Date.now()}`;
    console.info(`[rewrite-workspace] ${logLabel}: click -> ${downloadUrl}`);

    // Critical: browsers often require a direct user-gesture chain to start a download.
    // Create an iframe download immediately; if it fails, the fetch+blob path below will surface an error.
    const earlyIframe = document.createElement("iframe");
    earlyIframe.style.cssText =
      "position:fixed;left:-10000px;top:-10000px;width:1px;height:1px;border:0;opacity:0";
    earlyIframe.setAttribute("aria-hidden", "true");
    earlyIframe.src = downloadUrl;
    document.body.appendChild(earlyIframe);

    const response = await fetch(downloadUrl, { method: "GET", credentials: "same-origin" });
    console.info(`[rewrite-workspace] ${logLabel}: response ${response.status} ${response.headers.get("content-type") || ""}`);

    if (!response.ok) {
      const errorText = await response.text();
      let detail = errorText;
      try {
        const data = JSON.parse(errorText);
        detail = data.detail || errorText;
      } catch {
        // keep raw text
      }
      console.error(`[rewrite-workspace] ${logLabel} failed (${response.status}):`, detail);
      throw new Error(typeof detail === "string" ? detail : `Download failed (${response.status}).`);
    }

    const blob = await response.blob();
    console.info(`[rewrite-workspace] ${logLabel}: blob ${blob.size} bytes (${blob.type || "unknown"})`);
    const filename = filenameFromContentDisposition(
      response.headers.get("content-disposition"),
      fallbackFilename
    );

    const objectUrl = URL.createObjectURL(blob);
    const anchor = document.createElement("a");
    anchor.href = objectUrl;
    anchor.download = filename;
    anchor.rel = "noopener";
    anchor.style.display = "none";
    document.body.appendChild(anchor);
    anchor.click();
    anchor.remove();

    window.setTimeout(() => {
      URL.revokeObjectURL(objectUrl);
      earlyIframe.remove();
    }, 120000);

    console.info(`[rewrite-workspace] ${logLabel}: completed ${filename}`);
    return filename;
  }

  const statusEl = document.getElementById("rewriteStatus");
  const sectionsListEl = document.getElementById("selectedSectionsList");
  const actionToolbarEl = document.getElementById("actionToolbar");
  const originalDocumentEl = document.getElementById("originalDocument");
  const originalDocumentFrameEl = document.getElementById("originalDocumentFrame");
  const originalViewerLoadingEl = document.getElementById("originalViewerLoading");
  const sectionWorkspaceEmptyEl = document.getElementById("sectionWorkspaceEmpty");
  const sectionWorkspaceEditorEl = document.getElementById("sectionWorkspaceEditor");
  const sectionEditorEl = document.getElementById("sectionEditor");
  const sectionEditorToolbarEl = document.getElementById("sectionEditorToolbar");
  const sectionEditorImageInputEl = document.getElementById("sectionEditorImageInput");
  const sectionTitleInputEl = document.getElementById("sectionTitleInput");
  const sectionAutosaveStatusEl = document.getElementById("sectionAutosaveStatus");
  const sectionEditorFindInputEl = document.getElementById("sectionEditorFindInput");
  const sectionEditorShellEl = document.getElementById("sectionEditorShell");
  const editSectionBtnEl = document.getElementById("editSectionBtn");
  const saveSectionBtnEl = document.getElementById("saveSectionBtn");
  const cancelSectionBtnEl = document.getElementById("cancelSectionBtn");
  const sectionEditModeBadgeEl = document.getElementById("sectionEditModeBadge");
  const switchSectionDialogEl = document.getElementById("switchSectionDialog");
  const switchSaveBtnEl = document.getElementById("switchSaveBtn");
  const switchDiscardBtnEl = document.getElementById("switchDiscardBtn");
  const switchCancelBtnEl = document.getElementById("switchCancelBtn");
  const sectionEditDialogEl = document.getElementById("sectionEditDialog");
  const previewScrollEl = document.getElementById("previewScroll");
  const previewPaperShellEl = document.getElementById("previewPaperShell");
  const previewPaperZoomEl = document.getElementById("previewPaperZoom");
  const previewPaperEl = document.getElementById("previewPaper");
  const pdfPreviewFrameEl = document.getElementById("pdfPreviewFrame");
  const pdfPreviewLoadingEl = document.getElementById("pdfPreviewLoading");
  const pdfPreviewHighlightEl = document.getElementById("pdfPreviewHighlight");
  const pdfHeaderBandEl = document.getElementById("pdfHeaderBand");
  const pdfFooterBandEl = document.getElementById("pdfFooterBand");
  const previewHintEl = document.getElementById("previewHint");
  const previewToolbarStatusEl = document.getElementById("previewToolbarStatus");
  const downloadBtn = document.getElementById("downloadPreviewBtn");
  const downloadDocxBtn = document.getElementById("downloadDocxBtn");
  const generatePreviewBtn = document.getElementById("generatePreviewBtn");
  const dialog = document.getElementById("suggestionDialog");
  const dialogTitle = document.getElementById("dialogTitle");
  const dialogAction = document.getElementById("dialogAction");
  const dialogReason = document.getElementById("dialogReason");
  const dialogPreview = document.getElementById("dialogPreview");
  const newSectionDialog = document.getElementById("newSectionDialog");
  const newSectionModeEl = document.getElementById("newSectionMode");
  const newSectionTitleEl = document.getElementById("newSectionTitle");
  const newSectionEditorEl = document.getElementById("newSectionEditor");
  const newSectionToolbarEl = document.getElementById("newSectionToolbar");
  const newSectionSaveBtn = document.getElementById("newSectionSaveBtn");
  const newSectionCancelBtn = document.getElementById("newSectionCancelBtn");
  const newSectionImageInput = document.getElementById("newSectionImageInput");

  const ZOOM_LEVELS = [75, 90, 100, 110, 125];
  const MAX_CONCURRENT_IMAGE_LOADS = 8;
  const IMAGE_LOAD_MAX_RETRIES = 3;
  let imageLoadQueue = [];
  let imageLoadActive = 0;
  let lazyImageObserver = null;
  let session = null;
  let activeSectionId = null;
  let activeOutlineId = null;
  let activeNavItemId = null;
  let activeIssueId = null;
  let activeParagraphIds = [];
  let outlineCollapsedIds = new Set();
  let outlineDraftMenuEl = null;
  let outlineUsesPreview = false;
  let activeSuggestion = null;
  let decisionInFlight = false;
  let originalBlocks = [];
  let previewBlocks = [];
  let previewHtml = "";
  let previewMode = "pdf";
  let previewDocxUrl = "";
  let previewPdfUrl = "";
  let previewPdfReady = false;
  let finalPreviewReady = false;
  let previewStale = false;
  let generateInFlight = false;
  let sourceIsPdf = false;
  let sourcePdfUrl = "";
  let sourcePdfPageCount = 0;
  let reviewPdfPageCount = 0;
  let pendingOriginalPdfNav = null;
  let pendingOriginalDocNav = null;
  let pendingReviewPdfNav = null;
  let ignoreMiddleScrollSyncUntil = 0;
  let originalScrollTrackingBound = false;
  let originalPdfPageListenerBound = false;
  let currentReviewPreview = { kind: null, sourceUrl: "", loaded: false };
  let previewToolbarNoticeTimer = null;
  let zoomIndex = 2;
  const previewBlockIndex = new Map();
  let currentSuggestionIndex = 0;
  let pendingSuggestions = [];
  let suggestionsPollTimer = null;
  let sectionAnalysisCache = {};
  let sectionEditorDirty = false;
  let sectionEditorLastSavedText = "";
  let sectionAnalysisInFlightId = "";
  let sectionEditing = false;
  let editingSectionId = "";
  let sectionEditorBaselineHtml = "";
  let sectionEditorBaselineHeading = "";
  let sectionEditorAutosaveTimer = null;
  let sectionEditorSaveInFlight = null;
  let pendingSectionInsertAction = null;
  let aiSuggestionsOpen = false;
  let aiEnhancePromptBySection = {};
  let pendingEnhanceBySection = {};
  let pendingEnhanceBeforeHtmlBySection = {};
  let outlineCollapsedParentIds = new Set();
  let outlineCollapseDefaultsReady = false;
  let aiEnhanceResultsVisible = false;
  let wordDocumentEditorLoaded = false;
  let wordDocumentEditorToken = "";
  let wordDocumentMode = false;
  let wordDocumentForceReload = false;
  let tipTapApi = null;
  let tipTapInitPromise = null;
  /** Section whose body is currently loaded in TipTap (may lag activeSectionId during switches). */
  let tipTapContentSectionId = "";
  let tipTapSuppressDraftCache = false;
  const tipTapDraftBySection = Object.create(null);
  const tiptapToolbarEl = document.getElementById("tiptapToolbar");
  const tiptapToolsDropdownEl = document.getElementById("tiptapToolsDropdown");
  const tiptapToolsTriggerEl = document.getElementById("tiptapToolsTrigger");

  function setTiptapToolsOpen(open) {
    const isOpen = Boolean(open);
    if (tiptapToolsDropdownEl) tiptapToolsDropdownEl.classList.toggle("is-open", isOpen);
    if (tiptapToolsTriggerEl) tiptapToolsTriggerEl.setAttribute("aria-expanded", isOpen ? "true" : "false");
    if (tiptapToolbarEl) tiptapToolbarEl.hidden = !isOpen;
  }

  function closeTiptapToolsMenu() {
    setTiptapToolsOpen(false);
  }

  function suggestionsAreGenerating() {
    return Boolean(session?.meta?.suggestions_generating) && !session?.suggestions_generated;
  }

  function suggestionIsPending(item) {
    const status = String(item?.status || "pending").trim().toLowerCase();
    return !status || status === "pending";
  }

  function suggestionHasRewritableContent(item) {
    if (!item) return false;
    const action = String(item.action || "");
    const before = String(
      item.original_text || item.old_text || item.before_text || item.display_before || ""
    ).trim();
    const after = String(
      item.optimized_text || item.new_text || item.after_text || item.display_after || ""
    ).trim();
    if (action === "delete_paragraph") return Boolean(before);
    if (action === "merge_paragraphs" || String(item.apply_mode || "") === "merge") {
      return Boolean(after) && (Boolean(before) || (item.merge_paragraph_ids || []).length > 1);
    }
    return Boolean(before && after);
  }

  function suggestionIsReviewable(item) {
    return (
      suggestionIsPending(item) &&
      !item.accept_disabled &&
      Boolean(String(item.suggestion_id || "").trim()) &&
      suggestionHasRewritableContent(item)
    );
  }

  function validatedSuggestions() {
    return session?.llm_suggestions || session?.validated_suggestions || [];
  }

  function suggestionsNeedGeneration() {
    if (suggestionsAreGenerating()) return false;
    const count = validatedSuggestions().length;
    if (!session?.suggestions_generated) return true;
    if (count === 0 && session?.meta?.needs_regeneration) return true;
    const err = String(session?.meta?.suggestions_error || "");
    if (count === 0 && /interrupted|timed out|regenerat/i.test(err)) return true;
    return false;
  }

  function setStatus(message, isError = false) {
    statusEl.textContent = message;
    statusEl.classList.toggle("is-error", Boolean(isError));
    statusEl.style.background = "";
    statusEl.style.color = "";
  }

  async function fetchJson(path, options = {}) {
    const url = optimizerApiPath(path);
    const response = await fetch(url, {
      headers: { "Content-Type": "application/json", ...(options.headers || {}) },
      ...options,
    });
    const text = await response.text();
    let data = {};
    if (text) {
      try {
        data = JSON.parse(text);
      } catch {
        data = { detail: text };
      }
    }
    if (!response.ok) {
      if (response.status === 404) {
        console.warn("[rewrite-workspace] HTTP 404 for", url, data?.detail || data);
      }
      let detail = data.detail;
      let detailObject = null;
      if (detail && typeof detail === "object") {
        detailObject = detail;
        const msg = detail.message || "Request failed";
        const sid = detail.requested_suggestion_id || detail.suggestion_id || "";
        const existing = Array.isArray(detail.existing_suggestion_ids)
          ? detail.existing_suggestion_ids.join(", ")
          : "";
        detail = sid
          ? `${msg} (session=${detail.session_id || sessionId}, requested=${sid}` +
            (existing ? `, existing=[${existing}]` : "") +
            ")"
          : msg;
        if (/Suggestion not found/i.test(String(msg))) {
          detail =
            "That rewrite is no longer available. Wait for generation to finish, then open a validated suggestion.";
        }
      } else if (typeof detail !== "string") {
        detail = JSON.stringify(data.detail || data);
      }
      const error = new Error(detail || "Request failed");
      if (detailObject) error.detail = detailObject;
      throw error;
    }
    return data;
  }

  function navigationGroups() {
    const groups = Array.isArray(session?.navigation_groups) ? session.navigation_groups : [];
    // Client-side safety net: hide image placeholders unless image checklist is selected,
    // and keep only checklist-linked cards when the backend marked them.
    const allowImages = (session?.selected_checklist_items || []).some(
      (issue) => String(issue?.issue_type || "") === "image_detection"
    );
    return groups
      .map((group) => {
        const items = (group.items || []).filter((item) => {
          if (item?.is_selectable === false) return false;
          const label = String(item?.label || "").trim();
          const preview = String(item?.preview_text || "").trim();
          const looksLikeImage =
            /^image\s*\d*$/i.test(label) ||
            /^\[image(?:\s*\d*)?\]$/i.test(preview) ||
            /^\[image(?:\s*\d*)?\]$/i.test(label);
          if (looksLikeImage && !allowImages) return false;
          if (item?.checklist_linked === false) return false;
          return true;
        });
        return { ...group, items };
      })
      .filter((group) => (group.items || []).length > 0);
  }

  function paragraphIdsForSuggestion(suggestion) {
    const ids = [];
    const target = String(suggestion?.target_paragraph_id || suggestion?.paragraph_id || "").trim();
    if (target) ids.push(target);
    for (const item of suggestion?.merge_paragraph_ids || []) {
      const value = String(item || "").trim();
      if (value) ids.push(value);
    }
    return [...new Set(ids)];
  }

  const CHECKLIST_ACTION_BY_TYPE = {
    semantic_redundancy: "merge_paragraphs",
    low_information_density: "edit_sentence",
    verbosity_wordiness: "edit_sentence",
    over_explanation: "edit_sentence",
    structural_misfit: "replace_text",
    section_level_duplication: "merge_paragraphs",
    merge_content: "merge_paragraphs",
    irrelevant_content: "delete_paragraph",
    repeated_definitions: "merge_paragraphs",
    flow_breaks: "replace_text",
    passive_voice_overuse: "improve_gxp_language",
    formatting_inefficiency: "replace_text",
    image_detection: "crop_image",
    table_padding: "replace_text",
  };

  function checklistActionForIssue(issue) {
    const explicit = String(issue?.action || "").trim();
    if (explicit) return explicit;
    const type = String(issue?.issue_type || "").trim();
    if (type === "image_detection" && String(issue?.image_issue_kind || "") === "side_by_side") {
      return "merge_images_side_by_side";
    }
    return CHECKLIST_ACTION_BY_TYPE[type] || "replace_text";
  }

  function checklistItemsForSection(sectionId) {
    const mapping = session?.issue_to_sections || {};
    const items = (session?.selected_checklist_items || []).filter((issue) => {
      const issueId = String(issue?.id || issue?.issue_id || "").trim();
      const linked = mapping[issueId] || [];
      return linked.map(String).includes(String(sectionId));
    });
    if (activeIssueId) {
      return items.filter((issue) => String(issue?.id || issue?.issue_id || "") === String(activeIssueId));
    }
    return items;
  }

  function sectionSuggestions(sectionId, paragraphIds = null, { preferParagraphScope = true } = {}) {
    const allForSection = validatedSuggestions().filter((item) => {
      if (String(item.section_id) !== String(sectionId)) return false;
      if (activeIssueId && String(item.issue_id || "") !== String(activeIssueId)) return false;
      if (item.status === "rejected") return false;
      const status = String(item.status || "pending").toLowerCase();
      if (
        [
          "failed_validation",
          "blocked",
          "skipped",
          "llm_failed",
          "parse_failed",
          "compliance_failed",
          "semantic_failed",
          "reviewer_failed",
          "infrastructure_failed",
        ].includes(status) ||
        item.accept_disabled
      ) {
        return false;
      }
      return true;
    });
    if (!preferParagraphScope) return allForSection;
    const scopedParagraphIds = paragraphIds || activeParagraphIds;
    if (!scopedParagraphIds?.length) return allForSection;
    const scoped = allForSection.filter((item) => {
      const ids = paragraphIdsForSuggestion(item);
      if (!ids.length) return true;
      return ids.some((id) => scopedParagraphIds.includes(id));
    });
    // Nav items are finer-grained than checklist→section suggestions. If nothing
    // matches the exact paragraphs, fall back to all edit options for the section.
    return scoped.length ? scoped : allForSection;
  }

  function actionsForSection(sectionId, paragraphIds = null) {
    const suggestions = sectionSuggestions(sectionId, paragraphIds);
    const actions = [];
    const seen = new Set();
    const pushAction = (action) => {
      const key = String(action || "").trim();
      if (!key || seen.has(key)) return;
      seen.add(key);
      actions.push(key);
    };
    suggestions.forEach((item) => pushAction(item.action));
    checklistItemsForSection(sectionId).forEach((issue) => pushAction(checklistActionForIssue(issue)));
    return { actions, suggestions };
  }

  function setOriginalViewerLoading(message, visible = true) {
    if (!originalViewerLoadingEl) return;
    originalViewerLoadingEl.hidden = !visible;
    const label = originalViewerLoadingEl.querySelector("p");
    if (label && message) label.textContent = message;
  }

  function clearOriginalHighlights(doc = null) {
    const targetDoc = doc || originalDocumentFrameEl?.contentDocument;
    if (!targetDoc) return;
    targetDoc.querySelectorAll(".rewrite-target-highlight").forEach((node) => {
      node.classList.remove("rewrite-target-highlight");
    });
  }

  function outlineSearchText(node, paragraphId = "") {
    if (node) {
      const source = String(node.source_text || "").replace(/\s+/g, " ").trim();
      if (source) return source;
      const combined = `${String(node.number || "").trim()} ${String(node.heading || node.label || "").trim()}`
        .replace(/\s+/g, " ")
        .trim();
      if (combined) return combined;
    }
    return paragraphId ? searchTextForParagraph(paragraphId) : "";
  }

  function postPdfNavigate(frameEl, { page = null, query = "" } = {}) {
    if (!frameEl?.contentWindow) return false;
    const safePage = Number(page || 0) || 0;
    const needle = String(query || "").replace(/\s+/g, " ").trim();
    try {
      if (needle.length >= 4) {
        frameEl.contentWindow.postMessage(
          { type: "gxp-pdf-find", query: needle, page: safePage || 1 },
          "*"
        );
        return true;
      }
      if (safePage > 0) {
        frameEl.contentWindow.postMessage({ type: "gxp-pdf-scroll", page: safePage }, "*");
        return true;
      }
    } catch (error) {
      console.warn("[rewrite-workspace] PDF navigate failed:", error);
    }
    return false;
  }

  function highlightOriginalTargets(paragraphIds, { scroll = true, searchText = "" } = {}) {
    const ids = [...new Set((paragraphIds || []).map((item) => String(item || "").trim()).filter(Boolean))];
    const query = String(searchText || "").trim() || (ids[0] ? searchTextForParagraph(ids[0]) : "");
    if (!ids.length && !query) return;

    if (sourceIsPdf && sourcePdfUrl && originalDocumentFrameEl) {
      if (!scroll) return;
      const page = ids[0] ? resolvePdfPage(ids[0], sourcePdfPageCount) : null;
      const frameReady =
        Boolean(sourcePdfPageCount) &&
        Boolean(originalDocumentFrameEl.src) &&
        originalDocumentFrameEl.src !== "about:blank";
      if (frameReady) {
        postPdfNavigate(originalDocumentFrameEl, { page, query });
        return;
      }
      pendingOriginalPdfNav = { page, query };
      return;
    }

    const doc = originalDocumentFrameEl?.contentDocument;
    const frameReady = Boolean(doc?.body) && Boolean(originalDocumentFrameEl?.src) && originalDocumentFrameEl.src !== "about:blank";
    if (!frameReady) {
      if (scroll) pendingOriginalDocNav = { paragraphIds: ids, searchText: query };
      return;
    }

    clearOriginalHighlights(doc);
    let firstNode = null;
    for (const paragraphId of ids) {
      const node = doc.querySelector(`[data-paragraph-id="${CSS.escape(paragraphId)}"]`);
      if (node) {
        node.classList.add("rewrite-target-highlight");
        if (!firstNode) firstNode = node;
      }
    }

    // Fallback: locate heading/body text inside the original DOCX HTML when ids drift.
    if (!firstNode && query) {
      const needle = query.replace(/\s+/g, " ").trim().toLowerCase();
      if (needle.length >= 3) {
        const candidates = Array.from(
          doc.querySelectorAll("[data-paragraph-id], .docx-heading, h1, h2, h3, h4, h5, h6, .paragraph")
        );
        for (const node of candidates) {
          const text = String(node.textContent || "").replace(/\s+/g, " ").trim().toLowerCase();
          if (!text) continue;
          if (text === needle || text.includes(needle) || needle.includes(text.slice(0, Math.min(text.length, 48)))) {
            node.classList.add("rewrite-target-highlight");
            firstNode = node;
            break;
          }
        }
      }
    }

    if (scroll && firstNode) {
      firstNode.scrollIntoView({ behavior: "smooth", block: "start", inline: "nearest" });
    }
  }

  function flushPendingOriginalDocNav() {
    if (!pendingOriginalDocNav) return;
    const nav = pendingOriginalDocNav;
    pendingOriginalDocNav = null;
    ignoreMiddleScrollSyncUntil = Date.now() + 900;
    highlightOriginalTargets(nav.paragraphIds || activeParagraphIds, {
      scroll: true,
      searchText: nav.searchText || "",
    });
  }

  function setActiveOutlineHighlight(sectionId, paragraphId = "") {
    const sid = String(sectionId || "").trim();
    if (!sid) return;
    const changed = String(activeSectionId || "") !== sid;
    activeSectionId = sid;
    activeOutlineId = sid;
    if (paragraphId) activeParagraphIds = [String(paragraphId)];
    if (!changed || !sectionsListEl) return;

    sectionsListEl.querySelectorAll(".outline-row.active").forEach((row) => row.classList.remove("active"));
    sectionsListEl.querySelectorAll(".outline-draft-btn").forEach((btn) => btn.remove());
    const row = sectionsListEl.querySelector(`[data-node-select="${CSS.escape(sid)}"]`);
    if (!row) return;
    row.classList.add("active");
    const draft = document.createElement("button");
    draft.type = "button";
    draft.className = "outline-draft-btn";
    draft.dataset.nodeId = sid;
    draft.textContent = "Draft";
    draft.addEventListener("click", (event) => {
      event.stopPropagation();
      showDraftMenu(draft);
    });
    row.appendChild(draft);
    row.scrollIntoView({ block: "nearest", inline: "nearest" });
  }

  function outlineNodeForPdfPage(pageNumber) {
    const page = Number(pageNumber || 0) || 0;
    if (page < 1) return null;
    const nodes = outlineNodesForDisplay().filter((node) => node?.paragraph_id);
    let best = null;
    let bestPage = -1;
    for (const node of nodes) {
      const nodePage =
        pageForParagraph(node.paragraph_id, sourcePdfPageCount) ||
        estimatePageFromParagraph(node.paragraph_id, sourcePdfPageCount);
      if (!nodePage || nodePage > page) continue;
      if (nodePage >= bestPage) {
        best = node;
        bestPage = nodePage;
      }
    }
    return best;
  }

  function bindOriginalScrollTracking() {
    if (!originalDocumentFrameEl) return;

    // PDF middle panel: page changes sync outline highlight only (never Preview).
    if (sourceIsPdf) {
      if (!originalPdfPageListenerBound) {
        originalPdfPageListenerBound = true;
        window.addEventListener("message", (event) => {
          if (event.source !== originalDocumentFrameEl?.contentWindow) return;
          if (event.data?.type !== "gxp-pdf-page") return;
          if (Date.now() < ignoreMiddleScrollSyncUntil) return;
          const page = Number(event.data?.page || 0) || 0;
          if (page > 0) sourcePdfPageCount = Number(event.data?.pages || sourcePdfPageCount) || sourcePdfPageCount;
          const node = outlineNodeForPdfPage(page);
          if (node) {
            setActiveOutlineHighlight(node.section_id || node.id, node.paragraph_id);
          }
        });
      }
      return;
    }

    const doc = originalDocumentFrameEl.contentDocument;
    const win = originalDocumentFrameEl.contentWindow;
    if (!doc || !win) return;

    const nodes = outlineNodesForDisplay().filter((node) => node?.paragraph_id);
    if (!nodes.length) return;

    // Avoid stacking listeners each time the iframe reloads.
    if (win._gxpOutlineScrollHandler) {
      win.removeEventListener("scroll", win._gxpOutlineScrollHandler);
    }

    let ticking = false;
    const updateActive = () => {
      ticking = false;
      if (Date.now() < ignoreMiddleScrollSyncUntil) return;
      let candidate = null;
      let bestVisible = null;
      let bestVisibleArea = 0;
      const viewportHeight = win.innerHeight || doc.documentElement.clientHeight || 800;
      for (const node of nodes) {
        const el = doc.querySelector(`[data-paragraph-id="${CSS.escape(String(node.paragraph_id))}"]`);
        if (!el) continue;
        const rect = el.getBoundingClientRect();
        if (rect.bottom <= 0 || rect.top >= viewportHeight) continue;
        const visibleTop = Math.max(0, rect.top);
        const visibleBottom = Math.min(viewportHeight, rect.bottom);
        const visibleArea = Math.max(0, visibleBottom - visibleTop);
        if (visibleArea > bestVisibleArea) {
          bestVisibleArea = visibleArea;
          bestVisible = node;
        }
        // Prefer the last heading that has crossed near the top of the viewport.
        if (rect.top <= 140) candidate = node;
      }
      const chosen = candidate || bestVisible;
      if (chosen) {
        setActiveOutlineHighlight(chosen.section_id || chosen.id, chosen.paragraph_id);
      }
    };
    const onScroll = () => {
      if (ticking) return;
      ticking = true;
      win.requestAnimationFrame(updateActive);
    };
    win._gxpOutlineScrollHandler = onScroll;
    win.addEventListener("scroll", onScroll, { passive: true });
    originalScrollTrackingBound = true;
    updateActive();
  }

  async function waitForPdfReady(pdfUrl, {
    maxAttempts = 90,
    intervalMs = 2000,
    onWait = null,
  } = {}) {
    const url = String(pdfUrl || "").trim();
    if (!url) return { ready: false, processing: false };
    for (let attempt = 0; attempt < maxAttempts; attempt += 1) {
      const readiness = await ensurePdfSourceReady(url);
      if (readiness.ready) return readiness;
      if (typeof onWait === "function") {
        onWait(attempt + 1, maxAttempts, readiness);
      }
      if (!readiness.processing && attempt > 2) {
        return readiness;
      }
      await new Promise((resolve) => window.setTimeout(resolve, intervalMs));
    }
    return { ready: false, processing: true };
  }

  async function loadOriginalDocumentViewer() {
    // Middle panel is a section-scoped editable workspace (not a full-document viewer).
    if (!originalDocumentFrameEl) return true;
    setOriginalViewerLoading("Preparing original document…", true);

    // DOCX uploads must stay in DOCX view (no DOCX->PDF just for source viewer).
    if (!sourceIsPdf) {
      const htmlUrl = optimizerAssetPath(
        optimizerApiPath(
          `/rewrite/session/${encodeURIComponent(sessionId)}/source/html?embedded=1&t=${Date.now()}`
        )
      );
      return new Promise((resolve) => {
        let settled = false;
        const finish = (ok) => {
          if (settled) return;
          settled = true;
          setOriginalViewerLoading("", false);
          resolve(ok);
        };
        originalDocumentFrameEl.onload = () => {
          bindOriginalScrollTracking();
          flushPendingOriginalDocNav();
          setStatus("Original DOCX ready.");
          finish(true);
        };
        originalDocumentFrameEl.onerror = () => finish(false);
        originalDocumentFrameEl.src = htmlUrl;
        window.setTimeout(() => finish(true), 90000);
      });
    }

    const candidateUrls = [sourcePdfUrl, previewPdfUrl]
      .map((value) => String(value || "").trim())
      .filter(Boolean);

    if (!candidateUrls.length) {
      const htmlUrl = optimizerAssetPath(
        optimizerApiPath(
          `/rewrite/session/${encodeURIComponent(sessionId)}/source/html?embedded=1&t=${Date.now()}`
        )
      );
      return new Promise((resolve) => {
        let settled = false;
        const finish = (ok) => {
          if (settled) return;
          settled = true;
          setOriginalViewerLoading("", false);
          resolve(ok);
        };
        originalDocumentFrameEl.onload = () => {
          bindOriginalScrollTracking();
          flushPendingOriginalDocNav();
          finish(true);
        };
        originalDocumentFrameEl.onerror = () => finish(false);
        originalDocumentFrameEl.src = htmlUrl;
        window.setTimeout(() => finish(true), 90000);
      });
    }

    let readyUrl = "";
    for (const url of candidateUrls) {
      setOriginalViewerLoading(
        "Generating original PDF… large documents can take a minute on first open.",
        true
      );
      const readiness = await waitForPdfReady(url, {
        maxAttempts: 90,
        intervalMs: 2000,
        onWait: (attempt) => {
          if (attempt === 1 || attempt % 5 === 0) {
            setOriginalViewerLoading(
              `Generating original PDF… (${attempt * 2}s). Please wait — do not refresh.`,
              true
            );
            setStatus("Original PDF is still generating. Please wait.");
          }
        },
      });
      if (readiness.ready) {
        readyUrl = url;
        break;
      }
    }

    if (!readyUrl) {
      setOriginalViewerLoading("Still converting original PDF… retrying shortly.", true);
      setStatus("Original PDF is still converting. Keep this tab open.", true);
      window.setTimeout(() => {
        loadOriginalDocumentViewer().catch(() => null);
      }, 5000);
      return false;
    }

    // Only hand PDF.js a URL that already returned real PDF bytes (never 202).
    const targetSrc = buildPdfViewerUrl(readyUrl, {
      minimalToolbar: true,
      hideSidebar: true,
      chromeNone: true,
    });
    return new Promise((resolve) => {
      let settled = false;
      const finish = (ok) => {
        if (settled) return;
        settled = true;
        window.clearTimeout(timer);
        window.removeEventListener("message", onMessage);
        originalDocumentFrameEl.removeEventListener("error", onError);
        setOriginalViewerLoading("", false);
        if (ok) setStatus("Original PDF ready.");
        resolve(ok);
      };
      const onMessage = (event) => {
        if (event.source !== originalDocumentFrameEl.contentWindow) return;
        const type = event.data?.type;
        if (type === "gxp-pdf-ready") {
          sourcePdfPageCount = Number(event.data?.pages || 0) || sourcePdfPageCount;
          bindOriginalScrollTracking();
          if (pendingOriginalPdfNav) {
            const nav = pendingOriginalPdfNav;
            pendingOriginalPdfNav = null;
            window.setTimeout(() => {
              ignoreMiddleScrollSyncUntil = Date.now() + 900;
              postPdfNavigate(originalDocumentFrameEl, {
                page: resolvePdfPage(activeParagraphIds[0], sourcePdfPageCount) || nav.page,
                query: nav.query,
              });
            }, 200);
          }
          finish(true);
        }
        if (type === "gxp-pdf-error") {
          settled = true;
          window.clearTimeout(timer);
          window.removeEventListener("message", onMessage);
          setOriginalViewerLoading("PDF not ready yet. Retrying…", true);
          window.setTimeout(() => {
            loadOriginalDocumentViewer().then(resolve).catch(() => resolve(false));
          }, 3000);
        }
      };
      const onError = () => finish(false);
      const timer = window.setTimeout(() => finish(true), 90000);

      window.addEventListener("message", onMessage);
      originalDocumentFrameEl.addEventListener("error", onError, { once: true });
      originalDocumentFrameEl.src = targetSrc;
    });
  }

  function escapeHtml(value) {
    return String(value || "")
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;");
  }

  function selectedSectionIdSet() {
    return new Set(session?.selected_section_ids || []);
  }

  function blockIsInSelectedSection(block) {
    const selected = selectedSectionIdSet();
    if (!selected.size) return true;
    const sectionId = String(block?.section_id || "").trim();
    return sectionId ? selected.has(sectionId) : false;
  }

  function resolveImageUrl(url) {
    const value = String(url || "").trim();
    return value ? optimizerAssetPath(value) : "";
  }

  function lazyImageMarkup(url, { alt = "Image", className = "doc-image", eager = false } = {}) {
    const resolved = resolveImageUrl(url);
    if (!resolved) return "";
    const eagerAttr = eager ? ' data-eager="1"' : "";
    return `<img class="${className} lazy-image" data-src="${escapeHtml(resolved)}" alt="${escapeHtml(alt)}" loading="lazy" decoding="async"${eagerAttr} />`;
  }

  function drainImageLoadQueue() {
    while (imageLoadActive < MAX_CONCURRENT_IMAGE_LOADS && imageLoadQueue.length) {
      const image = imageLoadQueue.shift();
      if (!image || image.dataset.loaded === "1" || image.getAttribute("src")) {
        continue;
      }
      imageLoadActive += 1;
      loadLazyImage(image, 0).finally(() => {
        imageLoadActive -= 1;
        drainImageLoadQueue();
      });
    }
  }

  function queueLazyImage(image) {
    if (!image || image.dataset.loaded === "1" || image.getAttribute("src")) return;
    imageLoadQueue.push(image);
    drainImageLoadQueue();
  }

  function loadLazyImage(image, attempt) {
    const src = String(image.dataset.src || "").trim();
    if (!src) {
      return Promise.resolve();
    }
    return new Promise((resolve) => {
      const finish = () => {
        image.dataset.loaded = "1";
        image.classList.remove("is-loading");
        window.requestAnimationFrame(() => syncPreviewPaperLayout());
        resolve();
      };
      image.classList.add("is-loading");
      image.addEventListener(
        "load",
        () => {
          image.classList.add("is-loaded");
          finish();
        },
        { once: true }
      );
      image.addEventListener(
        "error",
        () => {
          if (attempt < IMAGE_LOAD_MAX_RETRIES) {
            window.setTimeout(() => {
              image.removeAttribute("src");
              loadLazyImage(image, attempt + 1).then(resolve);
            }, 400 * (attempt + 1));
            return;
          }
          image.classList.add("is-error");
          finish();
        },
        { once: true }
      );
      image.src = `${src}${src.includes("?") ? "&" : "?"}img_ts=${Date.now()}`;
    });
  }

  function ensureLazyImageObserver() {
    if (lazyImageObserver || typeof IntersectionObserver === "undefined") return lazyImageObserver;
    lazyImageObserver = new IntersectionObserver(
      (entries) => {
        entries.forEach((entry) => {
          if (!entry.isIntersecting) return;
          queueLazyImage(entry.target);
          lazyImageObserver.unobserve(entry.target);
        });
      },
      { rootMargin: "240px 0px" }
    );
    return lazyImageObserver;
  }

  function activateLazyImages(root = document) {
    const container = root?.querySelector ? root : document;
    const images = container.querySelectorAll
      ? [...container.querySelectorAll("img.lazy-image[data-src]:not([data-loaded='1'])")]
      : [];
    if (!images.length) return;

    const eager = images.filter((image) => image.dataset.eager === "1");
    const deferred = images.filter((image) => image.dataset.eager !== "1");
    eager.slice(0, MAX_CONCURRENT_IMAGE_LOADS).forEach((image) => queueLazyImage(image));

    const observer = ensureLazyImageObserver();
    if (observer) {
      deferred.forEach((image) => observer.observe(image));
      return;
    }
    deferred.forEach((image) => queueLazyImage(image));
  }

  function rebuildPreviewIndex() {
    previewBlockIndex.clear();
    if (!previewPaperEl) return;
    previewPaperEl.querySelectorAll("[data-paragraph-id]").forEach((node) => {
      const id = node.getAttribute("data-paragraph-id");
      if (id) previewBlockIndex.set(id, node);
    });
  }

  function normalizePreviewHtml(html) {
    let normalized = String(html || "");
    if (OPTIMIZER_API_BASE !== "/optimizer") {
      normalized = normalized.replace(/src="\/optimizer\//g, `src="${OPTIMIZER_API_BASE}/`);
    }
    normalized = normalized.replace(/<img(\s+[^>]*?)src="([^"]+)"([^>]*?)>/gi, (match, before, src, after) => {
      if (/lazy-image|data-src=/i.test(match)) return match;
      const attrs = `${before}${after}`;
      const classMatch = /class="([^"]*)"/i.exec(attrs);
      const classes = classMatch ? `${classMatch[1]} lazy-image` : "lazy-image";
      const withoutClass = attrs.replace(/\s*class="[^"]*"/gi, "");
      return `<img class="${classes}" data-src="${src}"${withoutClass} loading="lazy" decoding="async" />`;
    });
    return normalized;
  }

  function normalizePreviewSourceUrl(url) {
    return String(url || "").split("?")[0].trim();
  }

  function setPreviewToolbarNotice(message, { isError = false, autoClearMs = 6000 } = {}) {
    if (!previewToolbarStatusEl) return;
    if (previewToolbarNoticeTimer) {
      window.clearTimeout(previewToolbarNoticeTimer);
      previewToolbarNoticeTimer = null;
    }
    previewToolbarStatusEl.textContent = message || "";
    previewToolbarStatusEl.hidden = !message;
    previewToolbarStatusEl.classList.toggle("is-error", Boolean(isError));
    previewToolbarStatusEl.classList.toggle("is-loading", Boolean(message) && !isError);
    if (message && autoClearMs > 0) {
      previewToolbarNoticeTimer = window.setTimeout(() => {
        previewToolbarStatusEl.hidden = true;
        previewToolbarStatusEl.textContent = "";
        previewToolbarStatusEl.classList.remove("is-error", "is-loading");
      }, autoClearMs);
    }
  }

  function notifyPreviewUpdateFailed(
    message = "Preview update failed. Showing previous preview."
  ) {
    setPreviewToolbarNotice(message, { isError: true });
  }

  async function ensurePdfSourceReady(pdfUrl) {
    // Always probe the live endpoint. Stale previewPdfReady flags caused PDF.js to
    // load a regenerating URL and surface "Unexpected server response (202)".
    const checkUrl = optimizerAssetPath(
      `${pdfUrl}${pdfUrl.includes("?") ? "&" : "?"}inline=1&t=${Date.now()}`
    );
    try {
      const response = await fetch(checkUrl, {
        method: "GET",
        credentials: "same-origin",
        headers: { Range: "bytes=0-1023" },
      });
      const contentType = String(response.headers.get("content-type") || "").toLowerCase();
      try {
        response.body?.cancel?.();
      } catch {
        // ignore cancel errors
      }
      if (response.status === 202) {
        return { ready: false, processing: true };
      }
      if (response.status === 503) {
        return { ready: false, processing: true };
      }
      if (!(response.status === 200 || response.status === 206)) {
        return { ready: false, processing: false };
      }
      return { ready: contentType.includes("pdf"), processing: false };
    } catch (error) {
      console.warn("[rewrite-workspace] PDF readiness check failed:", error);
      return { ready: false, processing: false };
    }
  }

  function scrollReviewPreviewToParagraph(paragraphId, searchText = "") {
    if (!paragraphId || !pdfPreviewFrameEl?.src || pdfPreviewFrameEl.src === "about:blank") {
      return;
    }
    try {
      const query = String(searchText || "").trim() || searchTextForParagraph(paragraphId);
      const page = resolvePdfPage(paragraphId, reviewPdfPageCount || sourcePdfPageCount);
      if (currentReviewPreview.kind === "pdf") {
        if (currentReviewPreview.loaded && (reviewPdfPageCount || sourcePdfPageCount)) {
          postPdfNavigate(pdfPreviewFrameEl, { page, query });
          return;
        }
        pendingReviewPdfNav = { page, query, paragraphId };
        return;
      }
      const doc = pdfPreviewFrameEl.contentDocument;
      const node = doc?.querySelector(`[data-paragraph-id="${CSS.escape(paragraphId)}"]`);
      const scrollRoot = doc?.getElementById("wordViewerStageWrap");
      if (node && scrollRoot) {
        const nodeRect = node.getBoundingClientRect();
        const rootRect = scrollRoot.getBoundingClientRect();
        scrollRoot.scrollTop += nodeRect.top - rootRect.top - scrollRoot.clientHeight * 0.25;
        return;
      }
      if (node) {
        node.scrollIntoView({ behavior: "smooth", block: "center" });
      }
    } catch (error) {
      console.warn("[rewrite-workspace] Could not scroll review preview:", error);
    }
  }

  function setDownloadEnabled(enabled) {
    const canDownload = Boolean(enabled && finalPreviewReady && !previewStale);
    if (downloadDocxBtn) downloadDocxBtn.disabled = !canDownload;
    if (downloadBtn) downloadBtn.disabled = !canDownload;
    document.querySelectorAll("[data-download-format]").forEach((btn) => {
      btn.disabled = !canDownload;
    });
    if (!canDownload) closeDownloadMenu();
  }

  function closeDownloadMenu() {
    const panel = document.getElementById("downloadMenuPanel");
    if (panel) panel.hidden = true;
    if (downloadDocxBtn) downloadDocxBtn.setAttribute("aria-expanded", "false");
  }

  function toggleDownloadMenu() {
    if (!downloadDocxBtn || downloadDocxBtn.disabled) return;
    const panel = document.getElementById("downloadMenuPanel");
    if (!panel) return;
    const nextOpen = panel.hidden;
    panel.hidden = !nextOpen;
    downloadDocxBtn.setAttribute("aria-expanded", nextOpen ? "true" : "false");
  }

  function markPreviewStale(message = "") {
    previewStale = true;
    finalPreviewReady = false;
    previewPdfReady = false;
    setDownloadEnabled(false);
    if (message) {
      setPreviewToolbarNotice(message, { isError: false, autoClearMs: 0 });
    } else {
      setPreviewToolbarNotice("Document updated. Click Generate to rebuild Preview.", {
        isError: false,
        autoClearMs: 0,
      });
    }
  }

  function setFinalPreviewReady(ready) {
    finalPreviewReady = Boolean(ready);
    previewStale = !finalPreviewReady;
    setDownloadEnabled(finalPreviewReady);
  }

  function setPreviewMode(mode = "pdf") {
    const previewPanel = document.getElementById("previewPanel");
    const usesIframe = mode === "pdf" || mode === "docx_iframe";
    previewMode = mode;
    if (previewPanel) {
      previewPanel.classList.toggle("is-pdf", usesIframe);
      previewPanel.classList.toggle("is-docx", mode === "docx_html");
    }
    if (previewHintEl) {
      previewHintEl.hidden = true;
      previewHintEl.textContent = "";
    }
    syncPdfHeaderFooterBands(usesIframe);
  }

  function syncPdfHeaderFooterBands(visible = true) {
    if (pdfHeaderBandEl) pdfHeaderBandEl.hidden = true;
    if (pdfFooterBandEl) pdfFooterBandEl.hidden = true;
  }

  let pdfPreviewPollTimer = null;
  let pdfOverlayClearTimer = null;

  function setPdfPreviewLoading(message, visible = true, { persist = false, overlay = true } = {}) {
    if (!pdfPreviewLoadingEl) return;
    if (pdfOverlayClearTimer) {
      window.clearTimeout(pdfOverlayClearTimer);
      pdfOverlayClearTimer = null;
    }
    if (visible && overlay) {
      pdfPreviewLoadingEl.hidden = false;
      const label = pdfPreviewLoadingEl.querySelector("p");
      if (label) label.textContent = message || "Preparing PDF preview…";
      if (!persist) {
        pdfOverlayClearTimer = window.setTimeout(() => setPdfPreviewLoading("", false), 4500);
      }
    } else {
      pdfPreviewLoadingEl.hidden = true;
    }
  }

  function flashReviewPanelHighlight() {
    if (!pdfPreviewHighlightEl) return;
    pdfPreviewHighlightEl.hidden = false;
    pdfPreviewHighlightEl.classList.remove("is-active");
    void pdfPreviewHighlightEl.offsetWidth;
    pdfPreviewHighlightEl.classList.add("is-active");
    window.setTimeout(() => {
      pdfPreviewHighlightEl.classList.remove("is-active");
      pdfPreviewHighlightEl.hidden = true;
    }, 3000);
  }

  function searchTextForParagraph(paragraphId) {
    if (!paragraphId) return "";
    const outlineNode = outlineNodesFlat().find(
      (item) => String(item.paragraph_id || "") === String(paragraphId)
    );
    const fromOutline = outlineSearchText(outlineNode, "");
    if (fromOutline.length >= 4) return fromOutline;
    const block = (originalBlocks || []).find((item) => item.paragraph_id === paragraphId);
    const fromBlock = String(block?.text || block?.preview_text || "").replace(/\s+/g, " ").trim();
    if (fromBlock.length >= 4) return fromBlock;
    for (const group of navigationGroups()) {
      for (const item of group.items || []) {
        const ids = (item.paragraph_ids || []).map(String);
        if (ids.includes(String(paragraphId))) {
          const preview = String(item.preview_text || item.label || "").replace(/\s+/g, " ").trim();
          if (preview.length >= 4) return preview;
        }
      }
    }
    return fromBlock;
  }

  function estimatePageFromParagraph(paragraphId, pdfPageCount) {
    const pages = Number(pdfPageCount || 0) || 0;
    if (!paragraphId || pages < 1 || !(originalBlocks || []).length) return null;
    const idx = originalBlocks.findIndex((item) => String(item.paragraph_id) === String(paragraphId));
    if (idx < 0) return null;
    return Math.max(1, Math.min(pages, Math.round(((idx + 0.5) / originalBlocks.length) * pages)));
  }

  function pageForParagraph(paragraphId, pdfPageCount = null) {
    if (!paragraphId) return null;
    const block = (originalBlocks || []).find((item) => item.paragraph_id === paragraphId);
    const page = Number(block?.page_number || 0);
    if (page <= 0) return null;
    const pages = Number(pdfPageCount || sourcePdfPageCount || reviewPdfPageCount || 0) || 0;
    // DOCX page_number only tracks manual page breaks and often exceeds the real PDF length.
    if (pages > 0 && page > pages) return null;
    return page;
  }

  function resolvePdfPage(paragraphId, pdfPageCount = null) {
    const pages = Number(pdfPageCount || sourcePdfPageCount || reviewPdfPageCount || 0) || 0;
    const estimated = estimatePageFromParagraph(paragraphId, pages);
    const reported = pageForParagraph(paragraphId, pages);
    if (reported && pages > 0) {
      if (!estimated) return reported;
      const slack = Math.max(6, Math.ceil(pages * 0.1));
      if (Math.abs(reported - estimated) <= slack) return reported;
    }
    return estimated || reported || null;
  }

  function focusReviewPanel() {
    document.getElementById("previewPanel")?.scrollIntoView({ behavior: "smooth", block: "nearest" });
    if (previewScrollEl) {
      previewScrollEl.scrollTop = 0;
    }
  }

  async function showPdfPreview(
    url,
    { page = null, showLoading = false, highlightOnLoad = false, forceReload = false } = {}
  ) {
    if (!pdfPreviewFrameEl || !url) return false;

    const baseUrl = normalizePreviewSourceUrl(url);
    const sameLoadedPdf =
      !forceReload &&
      currentReviewPreview.loaded &&
      currentReviewPreview.kind === "pdf" &&
      currentReviewPreview.sourceUrl === baseUrl &&
      pdfPreviewFrameEl.src &&
      pdfPreviewFrameEl.src !== "about:blank";

    if (sameLoadedPdf) {
      setPreviewMode("pdf");
      if (page || pendingReviewPdfNav) {
        const nav = pendingReviewPdfNav || {};
        pendingReviewPdfNav = null;
        postPdfNavigate(pdfPreviewFrameEl, {
          page: page || nav.page,
          query: nav.query || "",
        });
      }
      if (highlightOnLoad) {
        flashReviewPanelHighlight();
        focusReviewPanel();
      }
      return true;
    }

    if (showLoading) {
      const useOverlay = !currentReviewPreview.loaded;
      setPdfPreviewLoading("Generating PDF preview…", true, { persist: true, overlay: useOverlay });
      setPreviewToolbarNotice("Updating preview…", { isError: false, autoClearMs: 0 });
    }

    // Never hand PDF.js a 202 URL — wait until real PDF bytes are available.
    const readiness = await waitForPdfReady(url, {
      maxAttempts: showLoading ? 90 : 3,
      intervalMs: 2000,
      onWait: (attempt) => {
        if (attempt === 1 || attempt % 5 === 0) {
          setPdfPreviewLoading(
            `Generating PDF preview… (${attempt * 2}s). Large documents convert in the background.`,
            true,
            { persist: true, overlay: !currentReviewPreview.loaded }
          );
          setPreviewToolbarNotice("PDF preview is still generating…", {
            isError: false,
            autoClearMs: 0,
          });
        }
      },
    });
    if (!readiness.ready) {
      if (readiness.processing) {
        setPreviewToolbarNotice("PDF preview is still generating…", {
          isError: false,
          autoClearMs: 0,
        });
        if (!currentReviewPreview.loaded) {
          setPdfPreviewLoading("PDF preview is still generating…", true, {
            persist: true,
            overlay: true,
          });
        }
      } else if (currentReviewPreview.loaded) {
        setPdfPreviewLoading("", false);
        notifyPreviewUpdateFailed();
      } else {
        setPdfPreviewLoading("", false);
        setPreviewToolbarNotice("", { autoClearMs: 0 });
      }
      return false;
    }

    const viewerUrl = buildPdfViewerUrl(url, {
      page,
      minimalToolbar: true,
      hideSidebar: true,
      chromeNone: true,
    });
    const previousSrc = pdfPreviewFrameEl.src;

    return new Promise((resolve) => {
      let settled = false;
      const finish = (ok) => {
        if (settled) return;
        settled = true;
        window.clearTimeout(timer);
        window.removeEventListener("message", onMessage);
        pdfPreviewFrameEl.removeEventListener("error", onError);
        setPdfPreviewLoading("", false);
        setPreviewToolbarNotice("", { autoClearMs: 0 });
        if (ok) {
          currentReviewPreview = { kind: "pdf", sourceUrl: baseUrl, loaded: true };
          previewPdfReady = true;
          setPreviewMode("pdf");
          if (highlightOnLoad) {
            flashReviewPanelHighlight();
            focusReviewPanel();
          }
          const nav = pendingReviewPdfNav;
          pendingReviewPdfNav = null;
          const navPage = page || nav?.page || null;
          const navQuery = nav?.query || "";
          if (navPage || navQuery) {
            window.setTimeout(() => {
              postPdfNavigate(pdfPreviewFrameEl, { page: navPage, query: navQuery });
            }, 250);
          }
          resolve(true);
          return;
        }
        if (previousSrc && previousSrc !== "about:blank") {
          pdfPreviewFrameEl.src = previousSrc;
        }
        if (currentReviewPreview.loaded) {
          notifyPreviewUpdateFailed();
        }
        resolve(false);
      };
      const onMessage = (event) => {
        if (event.source !== pdfPreviewFrameEl.contentWindow) return;
        const type = event.data?.type;
        if (type === "gxp-pdf-ready") {
          reviewPdfPageCount = Number(event.data?.pages || 0) || reviewPdfPageCount;
          finish(true);
        }
        if (type === "gxp-pdf-error") finish(false);
      };
      const onError = () => finish(false);
      const timer = window.setTimeout(() => finish(false), 45000);

      window.addEventListener("message", onMessage);
      pdfPreviewFrameEl.addEventListener("error", onError, { once: true });
      // Keep current preview visible until the viewer reports the PDF actually loaded.
      setPreviewMode(currentReviewPreview.kind === "docx" ? "docx_iframe" : "pdf");
      pdfPreviewFrameEl.src = viewerUrl;
    });
  }

  function headingLevelFromStyle(styleName) {
    const match = /heading\s*(\d)/i.exec(String(styleName || ""));
    return match ? Number(match[1]) : 0;
  }

  function renderPreviewFromBlocks(blocks, { scrollToParagraphId = null, highlightIds = [] } = {}) {
    if (!previewPaperEl) return;
    setPreviewMode("docx_html");
    const body = (blocks || [])
      .map((block) => {
        if (block.type === "image") {
          const caption = block.image_caption
            ? `<div class="image-caption">${escapeHtml(block.image_caption)}</div>`
            : "";
          const imageHtml = lazyImageMarkup(block.image_url, {
            alt: block.image_caption || block.text || "Image",
            className: "doc-image",
            eager: blockIsInSelectedSection(block),
          });
          return `<div class="paper-block paper-block--image" data-paragraph-id="${escapeHtml(block.paragraph_id || "")}">${imageHtml || '<div class="image-placeholder">[Image]</div>'}${caption}</div>`;
        }
        const level = block.type === "heading" ? headingLevelFromStyle(block.style) || 2 : 0;
        const headingClass =
          block.type === "heading" ? ` paper-block--heading level-${Math.min(6, Math.max(1, level))}` : " paper-block--paragraph";
        return `<div class="paper-block${headingClass}" data-paragraph-id="${escapeHtml(block.paragraph_id || "")}">${escapeHtml(block.text || "")}</div>`;
      })
      .join("");
    const { headerHtml, footerHtml } = previewHeaderFooterBands();
    previewPaperEl.innerHTML = `<div class="page"><div class="preview-page-body">${
      body || '<p class="paragraph normal">Preview is empty.</p>'
    }</div></div>`;
    rebuildPreviewIndex();
    applyZoom();
    activateLazyImages(previewPaperEl);
    bindPreviewImageLoadHandlers();
    observePreviewLayout();
    window.requestAnimationFrame(() => syncPreviewPaperLayout());
    if (scrollToParagraphId) {
      scrollPreviewToParagraph(scrollToParagraphId);
    }
    for (const paragraphId of highlightIds) {
      const node = previewPaperEl.querySelector(`[data-paragraph-id="${CSS.escape(paragraphId)}"]`);
      if (node) node.classList.add("preview-changed");
    }
  }

  function stopPdfPreviewPolling() {
    if (pdfPreviewPollTimer) {
      window.clearTimeout(pdfPreviewPollTimer);
      pdfPreviewPollTimer = null;
    }
  }

  async function showDocxPreviewInFrame({
    scrollToParagraphId = null,
    showLoading = true,
    forceReload = false,
    useSource = false,
  } = {}) {
    if (!pdfPreviewFrameEl) return false;

    const path = useSource
      ? `/rewrite/session/${encodeURIComponent(sessionId)}/source/html?embedded=1`
      : `/rewrite/session/${encodeURIComponent(sessionId)}/preview/html?embedded=1`;
    const url = optimizerApiPath(path);
    const baseUrl = normalizePreviewSourceUrl(url);
    const sameLoadedDocx =
      !forceReload &&
      currentReviewPreview.loaded &&
      currentReviewPreview.kind === "docx" &&
      currentReviewPreview.sourceUrl === baseUrl &&
      pdfPreviewFrameEl.src &&
      pdfPreviewFrameEl.src !== "about:blank";

    if (sameLoadedDocx) {
      setPreviewMode("docx_iframe");
      if (scrollToParagraphId) {
        scrollReviewPreviewToParagraph(scrollToParagraphId);
      }
      return true;
    }

    if (showLoading) {
      const useOverlay = !currentReviewPreview.loaded;
      setPdfPreviewLoading("Updating preview…", true, { persist: true, overlay: useOverlay });
      setPreviewToolbarNotice("Updating preview…", { isError: false, autoClearMs: 0 });
    }

    const fetchUrl = `${url}&t=${Date.now()}`;
    try {
      const response = await fetch(optimizerAssetPath(fetchUrl), { credentials: "same-origin" });
      if (!response.ok) {
        setPdfPreviewLoading("", false);
        setPreviewToolbarNotice("", { autoClearMs: 0 });
        if (currentReviewPreview.loaded) {
          notifyPreviewUpdateFailed();
        }
        return false;
      }
    } catch (error) {
      console.warn("[rewrite-workspace] DOCX preview fetch failed:", error);
      setPdfPreviewLoading("", false);
      setPreviewToolbarNotice("", { autoClearMs: 0 });
      if (currentReviewPreview.loaded) {
        notifyPreviewUpdateFailed();
      }
      return false;
    }

    const previousSrc = pdfPreviewFrameEl.src;
    return new Promise((resolve) => {
      let settled = false;
      const finish = (ok) => {
        if (settled) return;
        settled = true;
        pdfPreviewFrameEl.removeEventListener("load", onLoad);
        pdfPreviewFrameEl.removeEventListener("error", onError);
        setPdfPreviewLoading("", false);
        setPreviewToolbarNotice("", { autoClearMs: 0 });
        if (ok) {
          currentReviewPreview = { kind: "docx", sourceUrl: baseUrl, loaded: true };
          setPreviewMode("docx_iframe");
          if (scrollToParagraphId) {
            window.setTimeout(() => scrollReviewPreviewToParagraph(scrollToParagraphId), 500);
          }
          setStatus("DOCX preview ready.");
          resolve(true);
          return;
        }
        if (previousSrc && previousSrc !== "about:blank") {
          pdfPreviewFrameEl.src = previousSrc;
        }
        if (currentReviewPreview.loaded) {
          notifyPreviewUpdateFailed();
        }
        resolve(false);
      };
      const onLoad = () => finish(true);
      const onError = () => finish(false);
      const timer = window.setTimeout(() => finish(true), 45000);
      pdfPreviewFrameEl.addEventListener("load", () => {
        window.clearTimeout(timer);
        onLoad();
      });
      pdfPreviewFrameEl.addEventListener("error", () => {
        window.clearTimeout(timer);
        onError();
      });
      setPreviewMode("docx_iframe");
      pdfPreviewFrameEl.src = optimizerAssetPath(fetchUrl);
    });
  }

  function showHtmlInterimPreview() {
    return showDocxPreviewInFrame();
  }

  async function loadDocxHtmlPreview(options = {}) {
    return showDocxPreviewInFrame(options);
  }

  function kickoffPreviewPdfGeneration() {
    fetch(optimizerApiPath(`/rewrite/session/${sessionId}/preview?regenerate_pdf=1`), {
      credentials: "same-origin",
    }).catch((error) => console.warn("[rewrite-workspace] PDF generation kickoff failed:", error));
  }

  function pollPdfImagesReady({ attempt = 0, maxAttempts = 40 } = {}) {
    if (attempt >= maxAttempts) return;
    window.setTimeout(async () => {
      try {
        const payload = await fetchJson(`/rewrite/session/${sessionId}`);
        if (!payload) return;
        session = { ...session, ...payload, meta: { ...(session?.meta || {}), ...(payload.meta || {}) } };
        if (payload.preview_document?.paragraphs) {
          session.preview_document = payload.preview_document;
        }
        if (payload.section_map) {
          session.section_map = payload.section_map;
        }
        if (payload.meta?.outline_nodes) {
          session.meta.outline_nodes = payload.meta.outline_nodes;
          renderSections();
        }
        if (payload.meta?.pdf_images_ready) {
          const sid = String(activeSectionId || "").trim();
          if (sid) {
            delete tipTapDraftBySection[sid];
            renderSectionWorkspace(sid).catch(() => null);
          }
          return;
        }
      } catch (error) {
        console.warn("[rewrite-workspace] PDF image poll failed:", error);
      }
      pollPdfImagesReady({ attempt: attempt + 1, maxAttempts });
    }, attempt === 0 ? 1500 : 2500);
  }

  function pollPdfPreviewInBackground({ attempt = 0, maxAttempts = 60, scrollToPage = null } = {}) {
    stopPdfPreviewPolling();
    if (attempt >= maxAttempts) {
      setPdfPreviewLoading("", false);
      setStatus(
        "PDF preview is still generating. The document preview above will update when the PDF is ready.",
        true
      );
      return;
    }
    pdfPreviewPollTimer = window.setTimeout(async () => {
      try {
        const preview = await fetchJson(`/rewrite/session/${sessionId}/preview?regenerate_pdf=0`);
        previewPdfUrl = preview.preview_pdf_url || previewPdfUrl;
        previewPdfReady = Boolean(preview.preview_pdf_ready);
        if (preview.preview_pdf_error) {
          setStatus(preview.preview_pdf_error, true);
        }
        if (preview.preview_pdf_ready) {
          const url = previewPdfUrl || reviewPdfUrlForSession(Boolean((session?.accepted_changes || []).length));
          if (url) {
            const loaded = await showPdfPreview(url, {
              page: scrollToPage,
              highlightOnLoad: Boolean(scrollToPage),
              forceReload: true,
            });
            setPdfPreviewLoading("", false);
            if (loaded) {
              // Refresh original pane once source PDF is ready too.
              if (preview.source_pdf_ready || preview.source_is_pdf) {
                sourceIsPdf = true;
                sourcePdfUrl = preview.source_pdf_url || sourcePdfUrl;
                loadOriginalDocumentViewer().catch(() => null);
              }
              setStatus(
                scrollToPage
                  ? `PDF preview ready. Jumped to page ${scrollToPage}.`
                  : "PDF preview ready."
              );
              return;
            }
            // Status said ready but the PDF bytes were not usable yet — keep polling.
            previewPdfReady = false;
            pollPdfPreviewInBackground({
              attempt: attempt + 1,
              maxAttempts,
              scrollToPage,
            });
            return;
          }
          return;
        }
        // Hard failure (not pending): stop infinite "still generating" and show source.
        if (preview.preview_pdf_error && !preview.preview_pdf_pending) {
          setPdfPreviewLoading("", false);
          if ((preview.source_pdf_ready || sourceIsPdf) && sourcePdfUrl) {
            sourceIsPdf = true;
            await showPdfPreview(sourcePdfUrl, { page: scrollToPage });
            setPreviewToolbarNotice(preview.preview_pdf_error, {
              isError: true,
              autoClearMs: 12000,
            });
          }
          setStatus(preview.preview_pdf_error, true);
          return;
        }
        // While working PDF builds, show source PDF in review if available.
        if ((preview.source_pdf_ready || sourceIsPdf) && sourcePdfUrl) {
          sourceIsPdf = true;
          const shown = await showPdfPreview(sourcePdfUrl, { page: scrollToPage });
          if (shown) {
            setPdfPreviewLoading("", false);
            setPreviewToolbarNotice(
              (session?.accepted_changes || []).length
                ? "Updating review PDF…"
                : "Working PDF still generating in background…",
              {
                isError: false,
                autoClearMs: 8000,
              }
            );
          }
        }
        if (!preview.preview_pdf_pending && attempt > 0 && attempt % 5 === 0) {
          kickoffPreviewPdfGeneration();
        }
        pollPdfPreviewInBackground({ attempt: attempt + 1, maxAttempts, scrollToPage });
      } catch (error) {
        console.warn("[rewrite-workspace] PDF preview poll failed:", error);
        pollPdfPreviewInBackground({ attempt: attempt + 1, maxAttempts, scrollToPage });
      }
    }, attempt === 0 ? 400 : 2000);
  }

  function applySessionDecision(suggestion, decision) {
    const suggestions = validatedSuggestions();
    const match = suggestions.find((item) => item.suggestion_id === suggestion.suggestion_id) || suggestion;
    match.status = decision === "accept" ? "accepted" : "rejected";
    const sid = String(match.suggestion_id || "");
    if (decision === "accept") {
      session.accepted_changes = [
        ...(session.accepted_changes || []).filter((item) => String(item.suggestion_id) !== sid),
        { ...match },
      ];
      session.rejected_changes = (session.rejected_changes || []).filter(
        (item) => String(item.suggestion_id) !== sid
      );
    } else {
      session.rejected_changes = [
        ...(session.rejected_changes || []).filter((item) => String(item.suggestion_id) !== sid),
        { ...match },
      ];
      session.accepted_changes = (session.accepted_changes || []).filter(
        (item) => String(item.suggestion_id) !== sid
      );
    }
  }

  function blocksForMiddlePanel() {
    return originalBlocks;
  }

  function syncPreviewPaperLayout() {
    if (!previewPaperEl || !previewPaperShellEl || !previewPaperZoomEl) return;
    const level = ZOOM_LEVELS[zoomIndex];
    const scale = level / 100;
    previewPaperShellEl.classList.toggle("is-zoomed", level !== 100);
    if (level === 100) {
      previewPaperShellEl.style.minHeight = "";
      previewPaperShellEl.style.width = "";
      return;
    }
    const naturalHeight = previewPaperEl.offsetHeight;
    const naturalWidth = previewPaperZoomEl.offsetWidth || previewPaperEl.offsetWidth;
    previewPaperShellEl.style.minHeight = `${Math.ceil(naturalHeight * scale) + 32}px`;
    previewPaperShellEl.style.width = `${Math.ceil(naturalWidth * scale)}px`;
  }

  let previewResizeObserver = null;
  function observePreviewLayout() {
    if (!previewPaperEl || typeof ResizeObserver === "undefined") return;
    if (previewResizeObserver) previewResizeObserver.disconnect();
    previewResizeObserver = new ResizeObserver(() => {
      window.requestAnimationFrame(() => syncPreviewPaperLayout());
    });
    previewResizeObserver.observe(previewPaperEl);
  }

  function bindPreviewImageLoadHandlers() {
    if (!previewPaperEl) return;
    previewPaperEl.querySelectorAll("img").forEach((image) => {
      if (image.complete) return;
      const refresh = () => window.requestAnimationFrame(() => syncPreviewPaperLayout());
      image.addEventListener("load", refresh, { once: true });
      image.addEventListener("error", refresh, { once: true });
    });
    activateLazyImages(previewPaperEl);
  }

  function applyZoom() {
    if (!previewPaperZoomEl) return;
    const level = ZOOM_LEVELS[zoomIndex];
    previewPaperZoomEl.className = "preview-paper-zoom";
    if (level !== 100) {
      previewPaperZoomEl.classList.add(`zoom-${level}`);
    }
    if (zoomLabel) zoomLabel.textContent = `${level}%`;
    window.requestAnimationFrame(() => syncPreviewPaperLayout());
  }

  function renderOriginalDocument() {
    const body = blocksForMiddlePanel()
      .map((block) => {
        const classes = [
          "doc-block",
          block.type === "heading" ? "heading" : "",
          block.section_id === activeSectionId ? "highlight" : "",
        ]
          .filter(Boolean)
          .join(" ");
        if (block.type === "image") {
          const caption = block.image_caption ? `<div class="image-caption">${escapeHtml(block.image_caption)}</div>` : "";
          if (!blockIsInSelectedSection(block)) {
            return `<div class="${classes}" data-paragraph-id="${escapeHtml(block.paragraph_id || "")}"><div class="image-placeholder">[Image]</div>${caption}</div>`;
          }
          const imageHtml = lazyImageMarkup(block.image_url, {
            alt: block.image_caption || block.text || "Image",
            className: "doc-image",
            eager: block.section_id === activeSectionId,
          });
          return `<div class="${classes}" data-paragraph-id="${escapeHtml(block.paragraph_id || "")}">${imageHtml || '<div class="image-placeholder">[Image]</div>'}${caption}</div>`;
        }
        return `<div class="${classes}" data-paragraph-id="${escapeHtml(block.paragraph_id || "")}">${escapeHtml(block.text)}</div>`;
      })
      .join("");
    originalDocumentEl.innerHTML = `
      <div class="original-scroll">
        <div class="original-paper-shell">
          <div class="original-paper" aria-label="Original document content">${body}</div>
        </div>
      </div>
    `;
    activateLazyImages(originalDocumentEl);
  }

  function renderDocxPreviewFull({ preserveScroll = false, scrollToParagraphId = null } = {}) {
    if (!previewPaperEl) return;
    const scrollTop = preserveScroll ? previewScrollEl?.scrollTop ?? 0 : previewScrollEl?.scrollTop ?? 0;
    const { headerHtml, footerHtml } = previewHeaderFooterBands();
    if (previewHtml) {
      const normalized = normalizePreviewHtml(previewHtml);
      previewPaperEl.innerHTML = `<div class="page"><div class="preview-page-body">${normalized}</div></div>`;
    } else {
      previewPaperEl.innerHTML = `<div class="page"><div class="preview-page-body"><p class="paragraph normal">Preview is unavailable. Download DOCX to review the document.</p></div></div>`;
    }
    rebuildPreviewIndex();
    applyZoom();
    activateLazyImages(previewPaperEl);
    bindPreviewImageLoadHandlers();
    observePreviewLayout();
    window.requestAnimationFrame(() => syncPreviewPaperLayout());
    window.setTimeout(() => syncPreviewPaperLayout(), 250);
    if (preserveScroll && previewScrollEl) {
      previewScrollEl.scrollTop = scrollTop;
    }
    if (scrollToParagraphId) {
      scrollPreviewToParagraph(scrollToParagraphId);
    }
  }

  function scrollPreviewToParagraph(paragraphId) {
    if (!paragraphId || !previewPaperEl) return;
    const node = previewPaperEl.querySelector(`[data-paragraph-id="${paragraphId}"]`);
    if (node) {
      node.scrollIntoView({ behavior: "smooth", block: "center" });
      node.classList.add("preview-changed");
      window.setTimeout(() => node.classList.remove("preview-changed"), 2800);
    }
  }

  function refreshLivePreview(html, { highlightIds = [], scrollToId = null } = {}) {
    if (!html) return;
    previewHtml = html;
    const scrollTarget = scrollToId || (highlightIds.length ? highlightIds[0] : null);
    renderDocxPreviewFull({ preserveScroll: true, scrollToParagraphId: scrollTarget });
    for (const paragraphId of highlightIds) {
      const node = previewPaperEl?.querySelector(`[data-paragraph-id="${paragraphId}"]`);
      if (node) node.classList.add("preview-changed");
    }
  }

  async function fetchPreviewHtmlText() {
    const response = await fetch(
      optimizerApiPath(`/rewrite/session/${sessionId}/preview/html?t=${Date.now()}`),
      { headers: { Accept: "text/html" } }
    );
    const contentType = response.headers.get("content-type") || "";
    const body = await response.text();
    if (!response.ok) {
      let detail = body;
      if (contentType.includes("application/json")) {
        try {
          const data = JSON.parse(body);
          detail = data.detail || body;
        } catch {
          // keep raw body
        }
      }
      throw new Error(typeof detail === "string" ? detail : "Could not load document preview.");
    }
    if (contentType.includes("application/json")) {
      try {
        const data = JSON.parse(body);
        if (data.preview_html) return data.preview_html;
      } catch {
        // not JSON
      }
    }
    if (!body.trim()) {
      throw new Error("Document preview was empty.");
    }
    return body;
  }

  function reviewPdfUrlForSession(hasAccepted) {
    if (hasAccepted) {
      return previewPdfReady ? previewPdfUrl : previewPdfUrl || null;
    }
    if (previewPdfReady && previewPdfUrl) return previewPdfUrl;
    if (sourcePdfUrl) return sourcePdfUrl;
    return previewPdfUrl || null;
  }

  function isTemplateConversionSession() {
    const meta = session?.meta || {};
    return (
      String(meta.conversion_mode || "") === "manuscript_to_publication" ||
      Boolean(meta.template_aligned) ||
      Boolean(String(meta.publication_template_path || "").trim())
    );
  }

  async function loadLivePreview({ scrollToPage = null, forcePdfRefresh = false } = {}) {
    setStatus("Loading document viewers…");
    const preview = await fetchJson(
      `/rewrite/session/${sessionId}/preview?regenerate_pdf=${forcePdfRefresh ? "1" : "0"}`
    );
    previewBlocks = preview.preview_blocks || previewBlocks;
    sourceIsPdf = Boolean(preview.source_is_pdf);
    sourcePdfUrl =
      String(preview.source_pdf_url || "").trim() ||
      optimizerApiPath(`/rewrite/session/${sessionId}/source/pdf`);
    previewDocxUrl = preview.preview_docx_url || optimizerApiPath(`/rewrite/session/${sessionId}/preview/docx`);
    previewPdfUrl = preview.preview_pdf_url || optimizerApiPath(`/rewrite/session/${sessionId}/preview/pdf`);
    previewPdfReady = Boolean(preview.preview_pdf_ready);
    finalPreviewReady = Boolean(preview.final_preview_ready ?? session?.meta?.final_preview_ready);
    previewStale = Boolean(preview.preview_stale ?? session?.meta?.preview_stale ?? !finalPreviewReady);
    // Soften converter-missing noise: DOCX HTML preview does not need LibreOffice/Word.
    const pdfErr = String(preview.preview_pdf_error || "").trim();
    if (pdfErr && /LibreOffice|Microsoft Word/i.test(pdfErr)) {
      preview.preview_pdf_error = null;
      if (session?.meta) {
        session.meta.preview_pdf_error = null;
        session.meta.preview_pdf_optional = pdfErr;
      }
    }
    if (preview.conversion_mode || preview.template_aligned != null) {
      session.meta = {
        ...(session.meta || {}),
        conversion_mode: preview.conversion_mode || session?.meta?.conversion_mode,
        template_aligned: preview.template_aligned ?? session?.meta?.template_aligned,
        publication_template_path:
          preview.publication_template_path || session?.meta?.publication_template_path,
      };
    }
    setDownloadEnabled(finalPreviewReady && !previewStale);

    if (preview.preview_html_error) {
      console.warn("[rewrite-workspace] preview html error (ignored for PDF-first):", preview.preview_html_error);
    }
    if (preview.preview_ready === false) {
      throw new Error("Working preview DOCX was not found for this session.");
    }

    setPreviewMode("pdf");
    const conversionSession = isTemplateConversionSession();

    // Conversion workspace: show the template-filled rewrite (never the raw manuscript).
    if (conversionSession) {
      // Prefer DOCX HTML of the filled publication template so fonts/layout match Word.
      try {
        const okDocx = await showDocxPreviewInFrame({
          showLoading: true,
          forceReload: true,
          useSource: false,
        });
        if (okDocx) {
          setFinalPreviewReady(true);
          setPreviewToolbarNotice("Showing publication-template rewrite.", {
            isError: false,
            autoClearMs: 2500,
          });
          setStatus("Preview shows matched manuscript content inside the publication template.");
          return preview;
        }
      } catch (error) {
        console.warn("[rewrite-workspace] Template DOCX preview failed, trying PDF:", error);
      }
      if (previewPdfReady && previewPdfUrl) {
        const ok = await showPdfPreview(previewPdfUrl, {
          page: scrollToPage,
          showLoading: true,
          forceReload: true,
        });
        if (ok) {
          setFinalPreviewReady(true);
          setPreviewToolbarNotice("Publication template preview ready.", {
            isError: false,
            autoClearMs: 2500,
          });
          setStatus("Showing manuscript content rewritten into the publication template.");
          return preview;
        }
      }
      setPreviewToolbarNotice("Click Generate to rebuild the publication-template Preview.", {
        isError: false,
        autoClearMs: 0,
      });
      setStatus("Template preview is not ready yet. Click Generate.");
      return preview;
    }

    // Preview does not auto-rebuild. Show the last generated final preview when available,
    // otherwise show the original (same viewer engine) until the user clicks Generate.
    if (finalPreviewReady && previewPdfReady && previewPdfUrl) {
      const ok = await showPdfPreview(previewPdfUrl, {
        page: scrollToPage,
        showLoading: true,
        forceReload: forcePdfRefresh,
      });
      if (ok) {
        setPreviewToolbarNotice("Preview ready.", { isError: false, autoClearMs: 2500 });
        setStatus("Preview ready. Download is available.");
        return preview;
      }
    }

    if (sourceIsPdf && sourcePdfUrl) {
      await showPdfPreview(sourcePdfUrl, {
        page: scrollToPage,
        showLoading: true,
        forceReload: forcePdfRefresh,
      });
    } else {
      try {
        await showDocxPreviewInFrame({ showLoading: true, forceReload: false, useSource: true });
      } catch (error) {
        console.warn("[rewrite-workspace] Initial DOCX preview fallback failed:", error);
        if (sourcePdfUrl) {
          await showPdfPreview(sourcePdfUrl, { page: scrollToPage, showLoading: true });
        }
      }
    }
    if (previewStale || !finalPreviewReady) {
      setPreviewToolbarNotice("Click Generate to rebuild Preview from the latest document state.", {
        isError: false,
        autoClearMs: 0,
      });
    }
    setStatus("Section editor ready. Click Generate after edits to rebuild Preview.");
    return preview;
  }

  async function generateFinalPreview() {
    if (!sessionId || generateInFlight) return;
    if (sectionEditorDirty) {
      const saved = await saveSectionEditorContent({ immediate: true }).catch((error) => {
        setStatus(error?.message || "Could not save section edits before Generate.", true);
        return false;
      });
      if (saved === false) return;
    }
    generateInFlight = true;
    if (generatePreviewBtn) generatePreviewBtn.disabled = true;
    setDownloadEnabled(false);
    stopPdfPreviewPolling();
    setPreviewMode("pdf");
    setPdfPreviewLoading("Generating final Preview…", true, { persist: true, overlay: true });
    setPreviewToolbarNotice("Generating Preview from the latest document state…", {
      isError: false,
      autoClearMs: 0,
    });
    setStatus("Generating Preview…");
    try {
      const beforeHash = String(session?.meta?.final_document_hash || "").trim();
      console.info("[rewrite-workspace] generate_before", {
        session_id: sessionId,
        previous_final_hash: beforeHash,
        accepted_count: (session?.accepted_changes || []).length,
        preview_paragraphs: (session?.preview_document?.paragraphs || []).length,
      });
      const payload = await fetchJson(`/rewrite/session/${sessionId}/preview/generate`, {
        method: "POST",
        body: JSON.stringify({}),
      });
      console.info("[rewrite-workspace] generate_after", {
        session_id: sessionId,
        before: payload.document_state_before,
        after: payload.document_state_after,
        version: payload.final_preview_version,
        render_source: payload.preview_render_source,
        pdf_ready: payload.preview_pdf_ready,
        generate_ms: payload.generate_ms,
      });
      previewBlocks = payload.preview_blocks || previewBlocks;
      const version = String(payload.final_preview_version || Date.now());
      previewDocxUrl =
        payload.preview_docx_url ||
        optimizerApiPath(`/rewrite/session/${sessionId}/preview/docx?generated_only=1&v=${encodeURIComponent(version)}`);
      previewPdfUrl =
        payload.preview_pdf_url ||
        optimizerApiPath(`/rewrite/session/${sessionId}/preview/pdf?v=${encodeURIComponent(version)}`);
      previewPdfReady = Boolean(payload.preview_pdf_ready);
      sourceIsPdf = Boolean(payload.source_is_pdf ?? sourceIsPdf);
      session.meta = {
        ...(session.meta || {}),
        final_preview_ready: Boolean(payload.final_preview_ready),
        preview_stale: Boolean(payload.preview_stale),
        final_document_hash: payload.final_document_hash,
        final_preview_version: version,
        preview_render_source: payload.preview_render_source || "final_document_model",
      };
      setFinalPreviewReady(Boolean(payload.final_preview_ready ?? true));

      // Drop any cached original/source preview reference before loading FinalDocumentModel.
      currentReviewPreview = { kind: null, sourceUrl: "", loaded: false };
      if (pdfPreviewFrameEl) {
        pdfPreviewFrameEl.src = "about:blank";
      }

      let shown = false;
      // Prefer DOCX HTML for publication conversion (and whenever PDF isn't ready).
      // LibreOffice/Word are only needed for an optional PDF download/viewer mode.
      if (!previewPdfReady || isTemplateConversionSession()) {
        shown = await showDocxPreviewInFrame({ showLoading: true, forceReload: true });
      }
      if (!shown && previewPdfReady && previewPdfUrl) {
        console.info("[rewrite-workspace] preview_render_source", {
          url: previewPdfUrl,
          source: "final_document_model",
          version,
        });
        shown = await showPdfPreview(previewPdfUrl, {
          showLoading: true,
          forceReload: true,
        });
      }
      if (!shown && !sourceIsPdf) {
        shown = await showDocxPreviewInFrame({ showLoading: true, forceReload: true });
      }
      if (!shown) {
        throw new Error(payload.preview_pdf_error || "Preview generate finished but the viewer did not load.");
      }
      setFinalPreviewReady(true);
      const pdfSoftNote =
        !previewPdfReady &&
        String(payload.preview_pdf_error || session?.meta?.preview_pdf_optional || "").includes("LibreOffice");
      setPreviewToolbarNotice(
        pdfSoftNote
          ? "Preview ready (DOCX). PDF export needs LibreOffice or Word — optional."
          : "Preview generated. Download is ready.",
        {
          isError: false,
          autoClearMs: 5000,
        }
      );
      setStatus("Preview generated from latest document state. Download matches this Preview.");
    } catch (error) {
      console.error("[rewrite-workspace] Generate preview failed:", error);
      markPreviewStale(error?.message || "Generate failed.");
      setStatus(error?.message || "Could not generate Preview.", true);
      throw error;
    } finally {
      generateInFlight = false;
      if (generatePreviewBtn) generatePreviewBtn.disabled = false;
      setPdfPreviewLoading("", false);
    }
  }

  function renderDocumentPanels() {
    // Middle panel uses the original document iframe viewer.
  }

  function selectedSections() {
    const selected = new Set(session?.selected_section_ids || []);
    return (session?.section_map || []).filter((section) => selected.has(section.section_id));
  }

  const OUTLINE_NUMBER_RE = /^\s*(\d+(?:\.\d+)*\.?)\s*(.+)$/;
  const OUTLINE_NUMBER_ONLY_RE = /^\s*(\d+(?:\.\d+)*\.?)\s*$/;
  const OUTLINE_DATE_RE = /^(?:\d{1,2}[/-]\d{1,2}[/-]\d{2,4}|\d{1,2}-[A-Za-z]{3,9}-\d{2,4})(?:\s+\d{1,2}:\d{2}(?::\d{2})?)?$/;

  function parseOutlineHeading(text) {
    const raw = String(text || "").replace(/\s+/g, " ").trim();
    if (!raw) return null;
    const match = OUTLINE_NUMBER_RE.exec(raw);
    if (!match) return null;
    const numberRaw = String(match[1] || "").trim();
    const headingRaw = String(match[2] || "").trim().replace(/^[-:;,.\s]+/, "");
    if (!headingRaw) return null;
    if (OUTLINE_DATE_RE.test(headingRaw)) return null;
    if (/^\d{1,2}:\d{2}(?::\d{2})?/.test(headingRaw)) return null;
    if (/^(?:\/|-)\d/.test(headingRaw)) return null;
    if (!/[A-Za-z]/.test(headingRaw)) return null;
    if (/^(?:export date|review date|effective date|print date)$/i.test(headingRaw)) return null;
    const cleaned = headingRaw.replace(/\.{2,}\s*\d+\s*$/, "").trim();
    if (!cleaned) return null;
    const number = numberRaw.endsWith(".") ? numberRaw.slice(0, -1) : numberRaw;
    const level = Math.max(1, number.split(".").filter(Boolean).length);
    return { number, heading: cleaned, level };
  }

  function buildOutlineFromParagraphs(paragraphs) {
    const nodes = [];
    const byNumber = new Map();
    const rows = Array.isArray(paragraphs) ? paragraphs : [];
    for (let i = 0; i < rows.length; i += 1) {
      const paragraph = rows[i];
      const paragraphId = String(paragraph?.paragraph_id || "").trim();
      if (!paragraphId) continue;
      const text = String(paragraph?.text || "").replace(/\s+/g, " ").trim();
      let parsed = parseOutlineHeading(text);
      // Many docs split heading into two lines: "3.1." then "Production".
      if (!parsed) {
        const numberOnly = OUTLINE_NUMBER_ONLY_RE.exec(text);
        if (numberOnly) {
          const numberRaw = String(numberOnly[1] || "").trim();
          const number = numberRaw.endsWith(".") ? numberRaw.slice(0, -1) : numberRaw;
          let headingCandidate = "";
          let look = i + 1;
          while (look < rows.length && look <= i + 3) {
            const nextText = String(rows[look]?.text || "").replace(/\s+/g, " ").trim();
            if (!nextText) {
              look += 1;
              continue;
            }
            // Skip bullets/subclauses, keep section-like heading lines.
            if (/^(?:[a-z]\.|[ivxlcdm]+\.)\s*$/i.test(nextText)) {
              look += 1;
              continue;
            }
            if (OUTLINE_NUMBER_RE.test(nextText) || OUTLINE_NUMBER_ONLY_RE.test(nextText)) break;
            headingCandidate = nextText;
            break;
          }
          if (headingCandidate) {
            parsed = parseOutlineHeading(`${number} ${headingCandidate}`);
          }
        }
      }
      if (!parsed) continue;
      const sectionId = String(paragraph?.section_id || "") || String(activeSectionId || "") || "section-001";
      const parts = parsed.number.split(".");
      const parentNumber = parts.length > 1 ? parts.slice(0, -1).join(".") : "";
      const parentId = parentNumber ? byNumber.get(parentNumber) || null : null;
      const node = {
        id: sectionId,
        section_id: sectionId,
        parent_id: parentId,
        level: parsed.level,
        number: parsed.number,
        heading: parsed.heading,
        paragraph_id: paragraphId,
      };
      nodes.push(node);
      byNumber.set(parsed.number, sectionId);
    }
    return nodes;
  }

  function buildOutlineFromSessionMap() {
    const sections = selectedSections();
    const nodes = [];
    const visit = (section, parentId = null) => {
      if (!section) return;
      const sid = String(section.section_id || "");
      const pid =
        (section.paragraph_ids || [])[0] ||
        (section.paragraphs || [])[0]?.paragraph_id ||
        "";
      const number = String(section.section_number || "").trim();
      const heading = String(section.heading || "").trim();
      const level = Math.max(
        1,
        Number(section.heading_level || 0) || number.split(".").filter(Boolean).length || 1
      );
      nodes.push({
        id: sid || `section-${pid || nodes.length + 1}`,
        section_id: sid || activeSectionId || "section-001",
        parent_id: parentId,
        level,
        number,
        heading: heading || "Untitled Section",
        paragraph_id: String(pid || "").trim(),
        template_only: Boolean(section.template_only),
        source: String(section.source || ""),
      });
      (section.subsections || []).forEach((child) => visit(child, sid || parentId));
    };
    sections.forEach((section) => visit(section, null));
    return nodes;
  }

  function isHeaderFooterOutlineNode(node) {
    if (!node) return false;
    const source = String(node.source || node.kind || "").trim().toLowerCase();
    if (source === "header" || source === "footer") return true;
    const sid = String(node.section_id || node.id || "").trim().toLowerCase();
    if (sid === "header-section" || sid === "footer-section") return true;
    if (sid.startsWith("header-") || sid.startsWith("footer-")) return true;
    const heading = String(node.heading || node.source_text || "").replace(/\s+/g, " ").trim().toLowerCase();
    if (heading === "header" || heading === "footer") return true;
    const pid = String(node.paragraph_id || "").trim().toLowerCase();
    return pid.startsWith("p-header-") || pid.startsWith("p-footer-");
  }

  function abstractParentHeadings() {
    return new Set(["abstract", "summary", "executive summary"]);
  }

  function abstractNestedHeadings() {
    return new Set([
      "background",
      "background/objectives",
      "background / objectives",
      "background and objectives",
      "objectives",
      "objective",
      "aims",
      "aim",
      "methods",
      "method",
      "findings",
      "results",
      "interpretation",
      "conclusions",
      "conclusion",
      "funding",
      "keywords",
    ]);
  }

  function isTopLevelOutlineNode(node) {
    if (!node || isHeaderFooterOutlineNode(node)) return false;
    const heading = String(node.heading || node.source_text || "")
      .replace(/\s+/g, " ")
      .trim()
      .toLowerCase()
      .replace(/:$/, "");
    if (heading === "title page") return true;
    // Never treat body chapters nested under Title Page as subsections.
    const parent = outlineNodeById(String(node.parent_id || ""));
    const parentHeading = String(parent?.heading || parent?.source_text || "")
      .replace(/\s+/g, " ")
      .trim()
      .toLowerCase()
      .replace(/:$/, "");
    if (parentHeading === "title page" && Number(node.level || 1) <= 2) {
      const number = String(node.number || "").trim().replace(/\.$/, "");
      if (!number || number.split(".").filter(Boolean).length <= 1) return true;
    }
    // Structured-abstract children stay nested under Abstract/Summary.
    if (
      parent &&
      abstractParentHeadings().has(parentHeading) &&
      abstractNestedHeadings().has(heading)
    ) {
      return false;
    }
    // Respect explicit parent_id + level from section map for true subsections.
    if (node.parent_id && Number(node.level || 1) > 1) {
      return false;
    }
    const number = String(node.number || "")
      .trim()
      .replace(/\.$/, "");
    if (number) {
      const parts = number.split(".").filter(Boolean);
      if (!parts.length || parts.some((part) => !/^\d{1,3}$/.test(part))) return false;
      if (Number(parts[0]) > 99) return false;
      if (parts.length === 1) return true;
      return parts.length === 2 && parts[1] === "0";
    }
    if (Number(node.level || 1) <= 1 && !node.parent_id) return true;
    // Canonical manuscript chapters stay top-level when they are not nested.
    const canonical = new Set([
      "abstract",
      "summary",
      "introduction",
      "methods",
      "method",
      "materials and methods",
      "results",
      "discussion",
      "conclusion",
      "conclusions",
      "references",
      "objectives",
      "objective",
      "research in context",
      "declaration of interests",
      "data sharing",
      "acknowledgments",
      "acknowledgements",
    ]);
    if (canonical.has(heading) && Number(node.level || 1) <= 1 && !node.parent_id) return true;
    return false;
  }

  function isChildOutlineNode(node) {
    if (!node || isHeaderFooterOutlineNode(node)) return false;
    if (node.template_only || node?.source === "template") return false;
    if (isTopLevelOutlineNode(node)) return false;
    const number = String(node.number || "")
      .trim()
      .replace(/\.$/, "");
    if (number) {
      const parts = number.split(".").filter(Boolean);
      if (parts.length === 2 && parts[1] !== "0") return true;
    }
    const parent = outlineNodeById(String(node.parent_id || ""));
    const parentHeading = String(parent?.heading || parent?.source_text || "")
      .replace(/\s+/g, " ")
      .trim()
      .toLowerCase()
      .replace(/:$/, "");
    if (parentHeading === "title page") return false;
    if (
      parent &&
      abstractParentHeadings().has(parentHeading) &&
      abstractNestedHeadings().has(
        String(node.heading || node.source_text || "")
          .replace(/\s+/g, " ")
          .trim()
          .toLowerCase()
          .replace(/:$/, "")
      )
    ) {
      return true;
    }
    return Number(node.level || 1) > 1 || Boolean(node.parent_id);
  }

  function expandedOutlineParentId() {
    const active = outlineNodeById(activeSectionId);
    if (!active) return "";
    return isTopLevelOutlineNode(active)
      ? String(active.section_id || active.id || "")
      : String(active.parent_id || "");
  }

  function ensureOutlineCollapseDefaults() {
    if (outlineCollapseDefaultsReady) return;
    const parents = outlineNodesFlat().filter((node) => {
      if (!isTopLevelOutlineNode(node)) return false;
      const id = String(node.section_id || node.id || "");
      return outlineNodesFlat().some(
        (item) => isChildOutlineNode(item) && String(item.parent_id || "") === id
      );
    });
    if (!parents.length) {
      outlineCollapseDefaultsReady = true;
      return;
    }
    const keepOpen = expandedOutlineParentId();
    parents.forEach((node) => {
      const id = String(node.section_id || node.id || "");
      if (id && id !== keepOpen) outlineCollapsedParentIds.add(id);
    });
    outlineCollapseDefaultsReady = true;
  }

  function isOutlineParentExpanded(parentId) {
    const id = String(parentId || "");
    if (!id) return false;
    return !outlineCollapsedParentIds.has(id);
  }

  function outlineNodesForDisplay() {
    ensureOutlineCollapseDefaults();
    let all = outlineNodesFlat().filter((node) => !isHeaderFooterOutlineNode(node));
    if (isTemplateConversionSession()) {
      const templateKeys = templateSectionKeySet();
      if (templateKeys) {
        const byId = new Map(
          all.map((node) => [String(node.section_id || node.id || ""), node])
        );
        const keepIds = new Set();
        for (const node of all) {
          if (node?.template_only || node?.source === "template") continue;
          if (nodeMatchesTemplateKeys(node, templateKeys)) {
            let cursor = node;
            while (cursor) {
              const id = String(cursor.section_id || cursor.id || "");
              if (!id || keepIds.has(id)) break;
              keepIds.add(id);
              const parentId = String(cursor.parent_id || "");
              cursor = parentId ? byId.get(parentId) : null;
            }
          }
        }
        all = all.filter((node) => keepIds.has(String(node.section_id || node.id || "")));
      } else {
        all = all.filter((node) => !(node?.template_only || node?.source === "template"));
      }
    }
    return all.filter((node) => {
      if (node?.template_only || node?.source === "template") return false;
      if (isTopLevelOutlineNode(node)) return true;
      if (!isChildOutlineNode(node)) return false;
      return isOutlineParentExpanded(String(node.parent_id || ""));
    });
  }

  function normalizeSectionKey(value) {
    return normalizeOutlineText(value)
      .replace(/^\d+(?:\.\d+)*\.?\s*/, "")
      .replace(/:$/, "")
      .replace(/&/g, " and ")
      .replace(/\s+/g, " ")
      .trim();
  }

  function templateSectionKeySet() {
    const candidates = [
      session?.meta?.template_section_keys,
      session?.meta?.template_rewrite_stats?.template_section_keys,
    ];
    for (const rows of candidates) {
      if (!Array.isArray(rows) || !rows.length) continue;
      return new Set(
        rows
          .map((item) => normalizeSectionKey(item))
          .filter(Boolean)
      );
    }
    return null;
  }

  function nodeMatchesTemplateKeys(node, templateKeys) {
    if (!templateKeys) return true;
    if (node?.template_matched === true) return true;
    const key = normalizeSectionKey(node?.heading || node?.source_text || "");
    return Boolean(key) && templateKeys.has(key);
  }

  function outlineDepth(node) {
    if (isChildOutlineNode(node)) return 1;
    return 0;
  }

  function outlineNodesFlat() {
    const fromSessionOutline = Array.isArray(session?.meta?.outline_nodes)
      ? session.meta.outline_nodes
          .map((node) => ({
            ...node,
            id: String(node?.section_id || node?.id || ""),
            section_id: String(node?.section_id || node?.id || ""),
            parent_id: String(node?.parent_id || "") || null,
          }))
          .filter((node) => String(node.section_id || "").trim() && !isHeaderFooterOutlineNode(node))
      : [];
    if (fromSessionOutline.length) return fromSessionOutline;
    const fromOriginal = buildOutlineFromParagraphs(session?.original_document?.paragraphs || []).filter(
      (node) => !isHeaderFooterOutlineNode(node)
    );
    if (!outlineUsesPreview && fromOriginal.length) return fromOriginal;
    const fromPreview = buildOutlineFromParagraphs(session?.preview_document?.paragraphs || []).filter(
      (node) => !isHeaderFooterOutlineNode(node)
    );
    if (fromPreview.length) return fromPreview;
    if (fromOriginal.length) return fromOriginal;
    return buildOutlineFromSessionMap().filter((node) => !isHeaderFooterOutlineNode(node));
  }

  function outlineNodeById(nodeId) {
    return (
      outlineNodesFlat().find(
        (node) =>
          String(node.section_id || "") === String(nodeId) || String(node.id || "") === String(nodeId)
      ) || null
    );
  }

  function firstNavigationItem() {
    return outlineNodesForDisplay()[0] || outlineNodesFlat()[0] || null;
  }

  function sectionParagraphId(nodeIdOrSectionId) {
    const asNode = outlineNodeById(nodeIdOrSectionId);
    if (asNode?.paragraph_id) return asNode.paragraph_id;
    const section = (session?.section_map || []).find(
      (item) => String(item.section_id) === String(nodeIdOrSectionId)
    );
    const paragraph = (section?.paragraphs || []).find((item) => item.is_selectable !== false && !item.is_heading);
    return paragraph?.paragraph_id || (section?.paragraph_ids || [])[0] || null;
  }

  function isEditorEditableForActiveSection() {
    return Boolean(activeSectionId && editingSectionId && String(activeSectionId) === String(editingSectionId));
  }

  function sectionTitleText() {
    if (!sectionTitleInputEl) return "";
    if (sectionTitleInputEl instanceof HTMLInputElement) {
      return String(sectionTitleInputEl.value || "").trim();
    }
    return String(sectionTitleInputEl.textContent || "").trim();
  }

  function setSectionTitleText(value) {
    if (!sectionTitleInputEl) return;
    const text = String(value || "").trim();
    if (sectionTitleInputEl instanceof HTMLInputElement) {
      sectionTitleInputEl.value = text;
      return;
    }
    sectionTitleInputEl.textContent = text;
  }

  function outlineDisplayLabel(node) {
    if (!node) return "Untitled Section";
    return (
      String(node.source_text || "").replace(/\s+/g, " ").trim() ||
      `${String(node.number || "").trim()} ${String(node.heading || "").trim()}`.trim() ||
      "Untitled Section"
    );
  }

  function showSectionWorkspace(hasSection) {
    if (sectionWorkspaceEmptyEl) sectionWorkspaceEmptyEl.hidden = true;
    if (sectionWorkspaceEditorEl) sectionWorkspaceEditorEl.hidden = !hasSection;
  }

  function setEditorMode(editable) {
    const canEdit = Boolean(editable && activeSectionId);
    sectionEditing = canEdit;
    editingSectionId = canEdit ? String(activeSectionId || "") : "";
    tipTapApi?.setEditable(canEdit);
    if (sectionEditorEl) {
      sectionEditorEl.classList.toggle("is-readonly", !canEdit);
      // TipTap owns contenteditable — never set it on the host directly.
      if (sectionEditorEl.getAttribute("contenteditable") != null) {
        sectionEditorEl.removeAttribute("contenteditable");
      }
    }
    if (sectionTitleInputEl) {
      if (sectionTitleInputEl instanceof HTMLInputElement) {
        sectionTitleInputEl.disabled = !canEdit;
      } else {
        sectionTitleInputEl.contentEditable = canEdit ? "true" : "false";
      }
    }
    if (sectionEditorToolbarEl) {
      sectionEditorToolbarEl.querySelectorAll("button").forEach((button) => {
        button.disabled = !canEdit;
      });
    }
    if (tiptapToolbarEl) {
      tiptapToolbarEl.querySelectorAll("button").forEach((button) => {
        button.disabled = !canEdit;
      });
    }
    if (tiptapToolsTriggerEl) tiptapToolsTriggerEl.disabled = !canEdit;
    if (!canEdit) closeTiptapToolsMenu();
    if (sectionAutosaveStatusEl && !canEdit) {
      sectionAutosaveStatusEl.textContent = "";
    }
  }

  function markEditorBaseline() {
    sectionEditorBaselineHtml = String(tipTapApi?.getHtml?.() || sectionEditorEl?.innerHTML || "");
    sectionEditorBaselineHeading = sectionTitleText();
    sectionEditorDirty = false;
    sectionEditorLastSavedText = tipTapApi?.getText?.() || sectionEditorEl?.innerText || "";
  }

  function restoreEditorBaseline() {
    if (tipTapApi) tipTapApi.setHtml(sectionEditorBaselineHtml || "<p></p>");
    else if (sectionEditorEl) sectionEditorEl.innerHTML = sectionEditorBaselineHtml || "<p><br></p>";
    setSectionTitleText(sectionEditorBaselineHeading || "");
    sectionEditorDirty = false;
  }

  async function promptSectionSwitchDecision() {
    if (!switchSectionDialogEl) return "save";
    return new Promise((resolve) => {
      const finish = (value) => {
        switchSaveBtnEl?.removeEventListener("click", onSave);
        switchDiscardBtnEl?.removeEventListener("click", onDiscard);
        switchCancelBtnEl?.removeEventListener("click", onCancel);
        if (switchSectionDialogEl.open) switchSectionDialogEl.close();
        resolve(value);
      };
      const onSave = () => finish("save");
      const onDiscard = () => finish("discard");
      const onCancel = () => finish("cancel");
      switchSaveBtnEl?.addEventListener("click", onSave, { once: true });
      switchDiscardBtnEl?.addEventListener("click", onDiscard, { once: true });
      switchCancelBtnEl?.addEventListener("click", onCancel, { once: true });
      switchSectionDialogEl.showModal();
    });
  }

  async function selectOutlineNode(node) {
    if (!node) return;
    const nextSectionId = String(node.section_id || node.id || "");
    if (!nextSectionId) return;
    if (String(nextSectionId) === String(activeSectionId || "") && sectionWorkspaceEditorEl && !sectionWorkspaceEditorEl.hidden) {
      // Clicking an already-open parent toggles subsection visibility.
      if (isTopLevelOutlineNode(node)) {
        const hasChildren = outlineNodesFlat().some(
          (item) => isChildOutlineNode(item) && String(item.parent_id || "") === nextSectionId
        );
        if (hasChildren) {
          if (outlineCollapsedParentIds.has(nextSectionId)) outlineCollapsedParentIds.delete(nextSectionId);
          else outlineCollapsedParentIds.add(nextSectionId);
          renderSections();
          return;
        }
      }
      setActiveOutlineHighlight(nextSectionId);
      return;
    }
    // Opening a section expands its parent branch; other branches stay as the user left them.
    if (isTopLevelOutlineNode(node)) {
      outlineCollapsedParentIds.delete(nextSectionId);
    } else if (node.parent_id) {
      outlineCollapsedParentIds.delete(String(node.parent_id));
    }
    // Freeze the outgoing section body before activeSectionId changes.
    if (tipTapApi && tipTapContentSectionId) {
      tipTapDraftBySection[String(tipTapContentSectionId)] = {
        html: tipTapApi.getHtml(),
        heading: sectionTitleText(),
      };
    }
    if (sectionEditorDirty && tipTapContentSectionId && String(nextSectionId) !== String(tipTapContentSectionId)) {
      const previousActive = activeSectionId;
      activeSectionId = tipTapContentSectionId;
      const saved = await saveSectionEditorContent({ immediate: true }).catch((error) => {
        activeSectionId = previousActive;
        setStatus(error?.message || "Could not save section edits.", true);
        return false;
      });
      if (saved === false) return;
      activeSectionId = previousActive;
    }
    activeSectionId = nextSectionId;
    activeOutlineId = activeSectionId;
    activeNavItemId = null;
    activeIssueId = null;
    aiSuggestionsOpen = false;
    aiEnhanceResultsVisible = false;
    const paragraphId = String(node.paragraph_id || "").trim() || sectionParagraphId(activeSectionId);
    activeParagraphIds = paragraphId ? [paragraphId] : [];
    persistSelectedSection(activeSectionId, node).catch(() => null);
    await renderSectionWorkspace(activeSectionId);
    renderSections();
    renderActionToolbar(activeSectionId, activeParagraphIds);
  }

  function selectSection(sectionId) {
    if (!sectionId) return;
    const node =
      outlineNodeById(sectionId) ||
      outlineNodesFlat().find((item) => String(item.section_id) === String(sectionId)) ||
      firstNavigationItem();
    if (node) {
      selectOutlineNode(node).catch((error) => {
        setStatus(error?.message || "Could not switch section.", true);
      });
      return;
    }
    activeSectionId = String(sectionId);
    activeNavItemId = null;
    activeIssueId = null;
    activeParagraphIds = [];
    const paragraphId = sectionParagraphId(sectionId);
    if (paragraphId) activeParagraphIds = [paragraphId];
    renderSectionWorkspace(activeSectionId).catch(() => null);
    renderSections();
    renderActionToolbar(activeSectionId, activeParagraphIds);
  }

  function scrollReviewPdfToSection(sectionId, paragraphId = null, searchText = "") {
    const resolvedParagraphId = paragraphId || sectionParagraphId(sectionId);
    scrollReviewPreviewToParagraph(resolvedParagraphId, searchText);
  }

  function normalizeOutlineText(value) {
    return String(value || "")
      .replace(/\u00a0/g, " ")
      .replace(/\.{2,}.*$/, "")
      .replace(/\s+/g, " ")
      .trim()
      .toLowerCase();
  }

  function looksLikeTocLine(text) {
    const raw = String(text || "");
    return /\.{3,}/.test(raw) || /\.{2,}\s*\d+\s*$/.test(raw);
  }

  function isHeaderFooterNoiseText(text) {
    const value = normalizeOutlineText(text);
    if (!value) return false;
    if (value === "global operating procedure") return true;
    if (value === "title:" || value === "document no.:" || value === "effective date:" || value === "review date:") return true;
    if (/^export date/.test(value)) return true;
    if (/^\d{1,2}\/\d{1,2}\/\d{2,4}/.test(value) && value.includes("export")) return true;
    if (/^gl-[a-z0-9-]+$/i.test(value)) return true;
    if (value === "facility" || value === "global" || value === "department" || value === "sub department") return true;
    if (value === "corporate" || value === "corporate quality" || value === "quality" || value === "assurance") return true;
    if (/quality\/bbl/i.test(value) && value.length < 60) return true;
    if (/^pilli\b/i.test(value)) return true;
    if (/electronically signed/i.test(value)) return true;
    if (/^\*+$/.test(value)) return true;
    if (/^(exp|date)$/i.test(value)) return true;
    return false;
  }

  function isReliableSectionBoundaryNode(node) {
    if (!node || !isTopLevelOutlineNode(node)) return false;
    const heading = normalizeOutlineText(node.heading);
    const source = normalizeOutlineText(node.source_text);
    if (isHeaderFooterNoiseText(heading) || isHeaderFooterNoiseText(source)) return false;
    // Reject TOC/authorship artifacts that were promoted to outline rows.
    if (/\/[a-z]{2,}\//i.test(String(node.heading || "")) && String(node.heading || "").length < 80) return false;
    return true;
  }

  function findParagraphIndexForOutlineNode(node, paragraphs) {
    if (!node || !Array.isArray(paragraphs) || !paragraphs.length) return -1;
    const pid = String(node.paragraph_id || "").trim();
    if (pid) {
      const byId = paragraphs.findIndex((item) => String(item?.paragraph_id || "") === pid);
      if (byId >= 0) return byId;
    }
    const number = normalizeOutlineText(node.number).replace(/\.$/, "");
    const heading = normalizeOutlineText(node.heading);
    const combined = `${number} ${heading}`.trim();
    const source = normalizeOutlineText(node.source_text);

    for (let i = 0; i < paragraphs.length; i += 1) {
      const raw = String(paragraphs[i]?.text || "");
      if (looksLikeTocLine(raw)) continue;
      const text = normalizeOutlineText(raw);
      if (!text) continue;
      if (source && text === source) return i;
      if (combined && text === combined) return i;
      const nextRaw = String(paragraphs[i + 1]?.text || "");
      if (looksLikeTocLine(nextRaw)) {
        // keep scanning
      } else if (number && heading && text === number && normalizeOutlineText(nextRaw) === heading) {
        return i;
      }
      if (
        heading &&
        text === heading &&
        (!number || normalizeOutlineText(paragraphs[i - 1]?.text) === number) &&
        !looksLikeTocLine(String(paragraphs[i - 1]?.text || ""))
      ) {
        return i;
      }
    }

    // Missing X.0 anchors are common in PDF outlines — fall back to first X.1 body marker.
    if (/^\d+\.0$/.test(number)) {
      const major = number.split(".")[0];
      const markers = new Set([`${major}.1`, `${major}.1.`]);
      for (let i = 0; i < paragraphs.length; i += 1) {
        const raw = String(paragraphs[i]?.text || "");
        if (looksLikeTocLine(raw)) continue;
        const text = normalizeOutlineText(raw).replace(/\s+/g, "");
        if (markers.has(text) || markers.has(`${text}.`)) return i;
        if (text === `${major}.1` || text === `${major}.1.`) return i;
      }
    }
    return -1;
  }

  function sectionBoundaryNodesForEditor() {
    return outlineNodesForDisplay().filter((node) => isReliableSectionBoundaryNode(node));
  }

  function sectionBlocksForEditor(sectionId) {
    const sid = String(sectionId || "").trim();
    const paragraphs = session?.preview_document?.paragraphs || [];
    const activeNode = outlineNodeById(sid);
    const childIds = new Set(
      outlineNodesFlat()
        .filter((node) => isChildOutlineNode(node) && String(node.parent_id || "") === sid)
        .map((node) => String(node.section_id || node.id || ""))
        .filter(Boolean)
    );
    const allowedIds = new Set([sid, ...childIds]);

    // Prefer section_map order for parent + nested children so subheads stay visible.
    const mapSections = (session?.section_map || [])
      .filter((section) => allowedIds.has(String(section.section_id || "")))
      .sort(
        (a, b) =>
          Number(a.start_paragraph || a.paragraphs?.[0]?.paragraph_number || 0) -
          Number(b.start_paragraph || b.paragraphs?.[0]?.paragraph_number || 0)
      );
    if (mapSections.length) {
      const previewById = new Map(
        (paragraphs || [])
          .filter((item) => String(item?.paragraph_id || "").trim())
          .map((item) => [String(item.paragraph_id), item])
      );
      const rows = [];
      for (const section of mapSections) {
        const sectionOwnId = String(section.section_id || "");
        for (const item of section.paragraphs || []) {
          const text = String(item?.text || "").replace(/\s+/g, " ").trim();
          if (isHeaderFooterNoiseText(text)) continue;
          // Skip only the currently selected section's own H1 title row.
          if (
            item?.is_heading &&
            sectionOwnId === sid &&
            Number(item?.heading_level || section.heading_level || 1) <= 1
          ) {
            continue;
          }
          const preview = previewById.get(String(item?.paragraph_id || "")) || {};
          rows.push({
            ...item,
            // Prefer live preview geometry when section_map lost table flags.
            in_table:
              item?.in_table === true ||
              item?.in_table === 1 ||
              preview?.in_table === true ||
              preview?.in_table === 1,
            table_index:
              item?.table_index ?? preview?.table_index ?? -1,
            row_index: item?.row_index ?? preview?.row_index ?? -1,
            cell_index: item?.cell_index ?? preview?.cell_index ?? -1,
            section_id: sectionOwnId || sid,
            is_heading: Boolean(item?.is_heading),
            heading_level: Number(item?.heading_level || (item?.is_heading ? 2 : 0) || 0),
          });
        }
      }
      if (rows.length) return rows;
    }

    const nodes = sectionBoundaryNodesForEditor();
    const index = nodes.findIndex((node) => String(node.section_id || node.id || "") === sid);
    if (index >= 0) {
      const node = nodes[index];
      const start = findParagraphIndexForOutlineNode(node, paragraphs);
      if (start >= 0) {
        let end = paragraphs.length;
        for (let j = index + 1; j < nodes.length; j += 1) {
          const nextStart = findParagraphIndexForOutlineNode(nodes[j], paragraphs);
          if (nextStart > start) {
            end = nextStart;
            break;
          }
        }

        const startId = String(node.paragraph_id || paragraphs[start]?.paragraph_id || "").trim();
        const number = normalizeOutlineText(node.number);
        const heading = normalizeOutlineText(node.heading);
        const combined = `${number} ${heading}`.trim();
        const source = normalizeOutlineText(node.source_text);

        const otherMarkers = nodes
          .filter((_, i) => i !== index)
          .map((item) => ({
            number: normalizeOutlineText(item.number),
            heading: normalizeOutlineText(item.heading),
            combined: `${normalizeOutlineText(item.number)} ${normalizeOutlineText(item.heading)}`.trim(),
            source: normalizeOutlineText(item.source_text),
          }))
          .filter((item) => item.number || item.heading);

        const isForeignHeadingAt = (pos) => {
          const text = normalizeOutlineText(paragraphs[pos]?.text);
          const next = normalizeOutlineText(paragraphs[pos + 1]?.text);
          for (const marker of otherMarkers) {
            if (marker.combined && text === marker.combined) return true;
            if (marker.source && text === marker.source) return true;
            if (marker.number && marker.heading && text === marker.number && next === marker.heading) return true;
            if (
              marker.heading &&
              text === marker.heading &&
              marker.number &&
              normalizeOutlineText(paragraphs[pos - 1]?.text) === marker.number
            ) {
              return true;
            }
          }
          return false;
        };

        const rows = [];
        for (let i = start; i < end; i += 1) {
          const item = paragraphs[i];
          if (i > start && isForeignHeadingAt(i)) break;
          const text = String(item?.text || "").replace(/\s+/g, " ").trim();
          const lowered = text.toLowerCase();
          if (startId && String(item?.paragraph_id || "") === startId) continue;
          if (number && lowered === number) continue;
          if (heading && lowered === heading && Number(item?.heading_level || 1) <= 1) continue;
          if (combined && lowered === combined) continue;
          if (source && lowered === source) continue;
          if (isHeaderFooterNoiseText(text)) continue;
          rows.push({
            ...item,
            section_id: sid,
          });
        }
        if (rows.length) return rows;
      }
    }

    const fromPreview = paragraphs.filter((item) => allowedIds.has(String(item?.section_id || "").trim()));
    if (fromPreview.length) {
      return fromPreview.filter((item) => {
        if (!item?.is_heading) return true;
        return Number(item?.heading_level || 2) > 1 || String(item?.section_id || "") !== sid;
      });
    }

    const section = (session?.section_map || []).find((item) => String(item.section_id) === sid);
    if (Array.isArray(section?.paragraphs) && section.paragraphs.length) {
      return section.paragraphs.filter(
        (item) => !item?.is_heading || Number(item?.heading_level || 2) > 1
      );
    }
    return [];
  }

  function sectionHeadingNode(sectionId) {
    return outlineNodeById(sectionId) || outlineNodesFlat().find((item) => String(item.section_id || "") === String(sectionId || "")) || null;
  }

  function sectionBodyToHtml(blocks) {
    const items = Array.isArray(blocks) ? blocks : [];
    const parts = [];
    let index = 0;

    const renderTextBlock = (item) => {
      const type = String(item?.block_type || "text").toLowerCase();
      const paragraphId = String(item?.paragraph_id || "").trim();
      const idAttr = paragraphId ? ` data-paragraph-id="${escapeHtml(paragraphId)}"` : "";
      if (item?.is_heading) {
        const level = Math.min(3, Math.max(2, Number(item?.heading_level) || 2));
        return `<h${level}${idAttr}>${escapeHtml(String(item?.text || "").trim()) || "Untitled"}</h${level}>`;
      }
      if (type === "image") {
        const url = resolveEditorImageUrl(item);
        if (!url) {
          const caption = String(item?.image_caption || "").trim();
          return `<p${idAttr} class="image-placeholder">[Image${caption ? `: ${escapeHtml(caption)}` : ""}]</p>`;
        }
        const caption = String(item?.image_caption || "").trim();
        return `<figure class="docx-image-wrap"${idAttr}><img class="docx-image" src="${escapeHtml(url)}" alt="${escapeHtml(caption || "Image")}">${
          caption ? `<figcaption>${escapeHtml(caption)}</figcaption>` : ""
        }</figure>`;
      }
      const text = String(item?.text || "");
      const safe = escapeHtml(text).replace(/\n/g, "<br>");
      const looksLikeList = /^\s*(?:[a-z]|\d+)[.)]\s+/i.test(text) || /^\s*[-•]\s+/.test(text);
      const cls = looksLikeList ? "paragraph list-paragraph" : "paragraph normal";
      return `<div class="${cls}"${idAttr}><span class="content">${safe || "<br>"}</span></div>`;
    };

    const renderTableGroup = (group) => {
      const tableIndex = Number(group[0]?.table_index);
      const rowMap = new Map();
      group.forEach((item) => {
        const row = Number(item?.row_index);
        const cell = Number(item?.cell_index);
        if (!Number.isFinite(row) || !Number.isFinite(cell) || row < 0 || cell < 0) return;
        if (!rowMap.has(row)) rowMap.set(row, new Map());
        const cellMap = rowMap.get(row);
        if (!cellMap.has(cell)) cellMap.set(cell, []);
        cellMap.get(cell).push(item);
      });
      const rowIndexes = Array.from(rowMap.keys()).sort((a, b) => a - b);
      if (!rowIndexes.length) {
        return group.map(renderTextBlock).join("");
      }
      const maxCell = Math.max(
        0,
        ...rowIndexes.map((row) => Math.max(-1, ...Array.from(rowMap.get(row).keys())))
      );
      const rowsHtml = rowIndexes
        .map((row) => {
          const cellMap = rowMap.get(row);
          const cells = [];
          for (let cell = 0; cell <= maxCell; cell += 1) {
            const cellItems = cellMap.get(cell) || [];
            const paragraphs = cellItems.length
              ? cellItems
                  .map((item) => {
                    const paragraphId = String(item?.paragraph_id || "").trim();
                    const idAttr = paragraphId ? ` data-paragraph-id="${escapeHtml(paragraphId)}"` : "";
                    const text = String(item?.text || "");
                    return `<div class="table-cell-line"${idAttr}>${escapeHtml(text).replace(/\n/g, "<br>") || "<br>"}</div>`;
                  })
                  .join("")
              : "<div class=\"table-cell-line\"><br></div>";
            cells.push(`<td>${paragraphs}</td>`);
          }
          return `<tr>${cells.join("")}</tr>`;
        })
        .join("");
      const tableIndexAttr = Number.isFinite(tableIndex) ? ` data-table-index="${tableIndex}"` : "";
      return `<table class="word-table section-doc-table"${tableIndexAttr}><tbody>${rowsHtml}</tbody></table>`;
    };

    const isGenuineTableParagraph = (item) => {
      if (!item) return false;
      const inTable = item.in_table === true || item.in_table === 1 || item.in_table === "true";
      if (!inTable) return false;
      const tableIndex = Number(item.table_index);
      const rowIndex = Number(item.row_index);
      const cellIndex = Number(item.cell_index);
      return (
        Number.isFinite(tableIndex) &&
        tableIndex >= 0 &&
        Number.isFinite(rowIndex) &&
        rowIndex >= 0 &&
        Number.isFinite(cellIndex) &&
        cellIndex >= 0
      );
    };

    const shouldRenderGroupAsTable = (group) => {
      const members = (group || []).filter(isGenuineTableParagraph);
      if (members.length < 2) return false;
      const cols = new Set(members.map((item) => Number(item.cell_index)));
      const rows = new Set(members.map((item) => Number(item.row_index)));
      if (cols.size < 2) return false;
      if (rows.size < 2 && members.length < 4) return false;
      return true;
    };

    while (index < items.length) {
      const item = items[index];
      if (isGenuineTableParagraph(item)) {
        const tableIndex = Number(item.table_index);
        const group = [];
        while (
          index < items.length &&
          isGenuineTableParagraph(items[index]) &&
          Number(items[index].table_index) === tableIndex
        ) {
          group.push(items[index]);
          index += 1;
        }
        if (shouldRenderGroupAsTable(group)) {
          console.info("[editor-table]", {
            sourceElementType: "session_paragraphs",
            detectedType: "table",
            reason: "genuine_multi_cell_geometry",
            tableIndex,
            count: group.length,
          });
          parts.push(renderTableGroup(group));
        } else {
          console.info("[editor-table]", {
            sourceElementType: "session_paragraphs",
            detectedType: "paragraph_or_list",
            reason: "rejected_non_genuine_table_group",
            tableIndex,
            count: group.length,
          });
          group.forEach((entry) => parts.push(renderTextBlock(entry)));
        }
        continue;
      }
      parts.push(renderTextBlock(item));
      index += 1;
    }
    return `<div class="word-section-page">${parts.join("")}</div>`;
  }

  function syncWordHtmlWithPreviewBlocks(blocks) {
    if (!sectionEditorEl) return;
    const byId = new Map(
      (blocks || [])
        .filter((item) => String(item?.paragraph_id || "").trim())
        .map((item) => [String(item.paragraph_id), item])
    );
    sectionEditorEl.querySelectorAll("[data-paragraph-id]").forEach((el) => {
      const pid = String(el.getAttribute("data-paragraph-id") || "").trim();
      const block = byId.get(pid);
      if (!block) return;
      const next = String(block.text || "").trim();
      if (!next) return;
      const content = el.querySelector(".content") || el;
      const current = String(content.innerText || content.textContent || "").replace(/\s+/g, " ").trim();
      const normalizedNext = next.replace(/\s+/g, " ").trim();
      if (current === normalizedNext) return;
      // Keep Word HTML shell; replace only the editable text node.
      content.textContent = next;
    });
  }

  function sectionRangeParagraphIds(sectionId) {
    const sid = String(sectionId || "").trim();
    const nodes = outlineNodesForDisplay().filter((node) => String(node?.paragraph_id || "").trim());
    const index = nodes.findIndex((node) => String(node.section_id || node.id || "") === sid);
    if (index < 0) {
      const node = outlineNodeById(sid);
      const pid = String(node?.paragraph_id || "").trim();
      return { startId: pid, endId: "" };
    }
    const startId = String(nodes[index].paragraph_id || "").trim();
    const endId = index + 1 < nodes.length ? String(nodes[index + 1].paragraph_id || "").trim() : "";
    return { startId, endId };
  }

  function paragraphIdNumber(paragraphId) {
    const match = String(paragraphId || "").trim().match(/^p-(\d+)$/i);
    return match ? Number(match[1]) : 0;
  }

  function clearWordSectionHighlight() {
    if (!sectionEditorEl) return;
    sectionEditorEl.querySelectorAll(".word-section-highlight").forEach((el) => {
      el.classList.remove("word-section-highlight");
    });
  }

  function highlightWordSection(sectionId, { scroll = true } = {}) {
    if (!sectionEditorEl || !wordDocumentMode) return;
    clearWordSectionHighlight();
    const { startId, endId } = sectionRangeParagraphIds(sectionId);
    const startN = paragraphIdNumber(startId);
    const endN = endId ? paragraphIdNumber(endId) : Number.POSITIVE_INFINITY;
    if (!startN) return;
    let firstEl = null;
    sectionEditorEl.querySelectorAll("[data-paragraph-id]").forEach((el) => {
      const n = paragraphIdNumber(el.getAttribute("data-paragraph-id"));
      if (!n) return;
      if (n >= startN && n < endN) {
        el.classList.add("word-section-highlight");
        if (!firstEl) firstEl = el;
      }
    });
    // Also highlight nearest page sheet containing the section heading.
    const headingEl =
      sectionEditorEl.querySelector(`[data-paragraph-id="${CSS.escape(startId)}"]`) || firstEl;
    if (headingEl) {
      headingEl.classList.add("word-section-highlight");
      if (scroll) {
        const page = sectionEditorEl.closest(".section-editor-page") || sectionEditorEl.parentElement;
        const top =
          headingEl.getBoundingClientRect().top -
          (page?.getBoundingClientRect().top || 0) +
          (page?.scrollTop || 0) -
          24;
        if (page && typeof page.scrollTo === "function") {
          page.scrollTo({ top: Math.max(0, top), behavior: "smooth" });
        } else {
          headingEl.scrollIntoView({ behavior: "smooth", block: "start" });
        }
      }
    }
  }

  function collectBlocksFromRoot(root) {
    if (!root) return [];
    const blocks = [];
    const pushTextBlock = (text, extras = {}) => {
      const value = String(text || "").trim();
      if (!value && !extras.in_table) return;
      blocks.push({ type: "paragraph", text: value, ...extras });
    };
    const collectCellText = (td) => {
      const lines = Array.from(td.querySelectorAll(".table-cell-line, .table-paragraph, [data-paragraph-id]"));
      if (lines.length) {
        return {
          text: lines
            .map((line) => String(line.innerText || line.textContent || "").replace(/\s+\n/g, "\n").trim())
            .filter(Boolean)
            .join("\n"),
          paragraph_id: String(lines[0]?.getAttribute("data-paragraph-id") || "").trim(),
        };
      }
      return {
        text: String(td.innerText || td.textContent || "").replace(/\s+\n/g, "\n").trim(),
        paragraph_id: String(td.getAttribute("data-paragraph-id") || "").trim(),
      };
    };
    const walkNodes = (nodeRoot) => {
      Array.from(nodeRoot.childNodes || []).forEach((node) => {
        if (node.nodeType === Node.TEXT_NODE) {
          pushTextBlock(node.textContent || "", {});
          return;
        }
        if (!(node instanceof HTMLElement)) return;
        const tag = node.tagName.toLowerCase();
        if (
          node.classList.contains("word-section-page") ||
          node.classList.contains("word-editor-document") ||
          node.classList.contains("word-page-sheet") ||
          node.classList.contains("word-page-content")
        ) {
          walkNodes(node);
          return;
        }
        if (tag === "figure") {
          const img = node.querySelector("img");
          if (img) {
            blocks.push({
              type: "image",
              data_url: String(img.getAttribute("src") || ""),
              caption: String(node.querySelector("figcaption")?.textContent || "").trim(),
              paragraph_id: String(node.getAttribute("data-paragraph-id") || "").trim(),
            });
          }
          return;
        }
        if (tag === "img") {
          blocks.push({ type: "image", data_url: String(node.getAttribute("src") || ""), caption: "" });
          return;
        }
        if (tag === "table" || node.classList.contains("word-table")) {
          const tableIndex = Number(node.getAttribute("data-table-index"));
          const rows = Array.from(node.querySelectorAll(":scope > tbody > tr, :scope > tr")).map((tr) =>
            Array.from(tr.querySelectorAll(":scope > th, :scope > td")).map((cell) => collectCellText(cell))
          );
          blocks.push({
            type: "table",
            table_index: Number.isFinite(tableIndex) ? tableIndex : 0,
            rows,
          });
          return;
        }
        if (tag === "ul" || tag === "ol") {
          Array.from(node.querySelectorAll(":scope > li")).forEach((li) => {
            const bullet = tag === "ul" ? "- " : "";
            pushTextBlock(`${bullet}${String(li.innerText || li.textContent || "").trim()}`, {
              paragraph_id: String(li.getAttribute("data-paragraph-id") || "").trim(),
            });
          });
          return;
        }
        const content = node.querySelector?.(".content");
        const text = content
          ? String(content.innerText || content.textContent || "")
          : String(node.innerText || node.textContent || "");
        pushTextBlock(text, {
          paragraph_id: String(node.getAttribute("data-paragraph-id") || "").trim(),
        });
      });
    };
    walkNodes(root);
    return blocks;
  }

  function collectActiveSectionEditorBlocks() {
    if (!sectionEditorEl) return [];
    if (!wordDocumentMode) return collectBlocksFromRoot(sectionEditorEl);
    const { startId, endId } = sectionRangeParagraphIds(activeSectionId || editingSectionId);
    const startN = paragraphIdNumber(startId);
    const endN = endId ? paragraphIdNumber(endId) : Number.POSITIVE_INFINITY;
    if (!startN) return collectBlocksFromRoot(sectionEditorEl);

    const blocks = [];
    const seenTables = new Set();
    sectionEditorEl.querySelectorAll("[data-paragraph-id], table.word-table").forEach((el) => {
      if (el.matches?.("table.word-table")) {
        const tableIndex = Number(el.getAttribute("data-table-index"));
        const key = Number.isFinite(tableIndex) ? `t-${tableIndex}` : el;
        if (seenTables.has(key)) return;
        // Include table if it sits visually between section bounds by nearby paragraph ids.
        const nearby = el.querySelector("[data-paragraph-id]");
        const nearbyN = paragraphIdNumber(nearby?.getAttribute("data-paragraph-id"));
        // Tables often lack paragraph ids on cells in this renderer; include when overlapped by highlight.
        const highlighted = el.querySelector(".word-section-highlight") || el.classList.contains("word-section-highlight");
        const inRange = nearbyN ? nearbyN > startN && nearbyN < endN : highlighted;
        if (!inRange && !highlighted) return;
        seenTables.add(key);
        const rows = Array.from(el.querySelectorAll(":scope > tbody > tr, :scope > tr")).map((tr) =>
          Array.from(tr.querySelectorAll(":scope > th, :scope > td")).map((cell) => ({
            text: String(cell.innerText || cell.textContent || "").replace(/\s+\n/g, "\n").trim(),
            paragraph_id: "",
          }))
        );
        blocks.push({ type: "table", table_index: Number.isFinite(tableIndex) ? tableIndex : 0, rows });
        return;
      }
      const n = paragraphIdNumber(el.getAttribute("data-paragraph-id"));
      if (!n || n <= startN || n >= endN) return;
      if (el.closest("table.word-table")) return;
      const content = el.querySelector?.(".content");
      const text = content
        ? String(content.innerText || content.textContent || "")
        : String(el.innerText || el.textContent || "");
      const value = text.trim();
      if (!value) return;
      if (el.querySelector("img")) {
        const img = el.querySelector("img");
        blocks.push({
          type: "image",
          data_url: String(img.getAttribute("src") || ""),
          caption: "",
          paragraph_id: String(el.getAttribute("data-paragraph-id") || "").trim(),
        });
        return;
      }
      blocks.push({
        type: "paragraph",
        text: value,
        paragraph_id: String(el.getAttribute("data-paragraph-id") || "").trim(),
      });
    });
    return blocks;
  }

  function cacheActiveTiptapDraft() {
    if (tipTapSuppressDraftCache || !tipTapApi) return;
    const sid = String(tipTapContentSectionId || activeSectionId || editingSectionId || "").trim();
    if (!sid) return;
    tipTapDraftBySection[sid] = {
      html: tipTapApi.getHtml(),
      heading: sectionTitleText(),
    };
  }

  function waitForTiptapFactory(timeoutMs = 20000) {
    if (window.GxpTiptapSectionEditor?.createTiptapSectionEditor) {
      return Promise.resolve(window.GxpTiptapSectionEditor);
    }
    return new Promise((resolve, reject) => {
      const started = Date.now();
      const timer = window.setInterval(() => {
        if (window.GxpTiptapSectionEditor?.createTiptapSectionEditor) {
          window.clearInterval(timer);
          resolve(window.GxpTiptapSectionEditor);
          return;
        }
        if (Date.now() - started > timeoutMs) {
          window.clearInterval(timer);
          reject(new Error("TipTap editor failed to load. Check network access to the module CDN."));
        }
      }, 50);
    });
  }

  async function ensureTiptapEditor() {
    if (tipTapApi) return tipTapApi;
    if (tipTapInitPromise) return tipTapInitPromise;
    tipTapInitPromise = (async () => {
      const factory = await waitForTiptapFactory();
      tipTapApi = factory.createTiptapSectionEditor({
        element: sectionEditorEl,
        placeholder: "Start writing…",
        onUpdate: () => {
          if (!isEditorEditableForActiveSection()) return;
          sectionEditorDirty = true;
          if (sectionAutosaveStatusEl) sectionAutosaveStatusEl.textContent = "Unsaved changes";
          scheduleSectionEditorAutosave();
          cacheActiveTiptapDraft();
        },
        onBlur: (event) => flushSectionEditorOnBlur(event),
      });
      return tipTapApi;
    })().catch((error) => {
      tipTapInitPromise = null;
      throw error;
    });
    return tipTapInitPromise;
  }

  function resolveEditorImageUrl(item) {
    const direct = String(item?.data_url || item?.image_url || "").trim();
    if (direct) return direct;
    const path = String(item?.image_path || "").trim();
    if (!path) return "";
    const filename = path.split(/[/\\]/).pop();
    return resolveImageUrl(
      optimizerApiPath(`/rewrite/session/${sessionId}/assets/${encodeURIComponent(filename)}`)
    );
  }

  async function renderSectionWorkspace(sectionId) {
    const sid = String(sectionId || "").trim();
    if (!sid || !sectionEditorEl) {
      showSectionWorkspace(false);
      setEditorMode(false);
      return;
    }

    // Persist the body currently in TipTap under the section it belongs to (not the target).
    if (tipTapApi && tipTapContentSectionId && String(tipTapContentSectionId) !== sid) {
      tipTapDraftBySection[String(tipTapContentSectionId)] = {
        html: tipTapApi.getHtml(),
        heading: sectionTitleText(),
      };
    }

    const node = sectionHeadingNode(sid);
    const blocks = sectionBlocksForEditor(sid);
    const renderToken = `${sid}:${Date.now()}`;
    sectionEditorEl.dataset.renderToken = renderToken;
    showSectionWorkspace(true);
    setSectionTitleText(outlineDisplayLabel(node));
    setEditorMode(true);
    sectionEditorEl.classList.remove("word-section-editor", "word-document-editor");
    sectionEditorEl.classList.add("tiptap-editor-host");
    sectionEditorEl.dataset.sectionId = sid;
    sectionTitleInputEl?.classList.remove("is-document-mode");
    if (sectionTitleInputEl && !(sectionTitleInputEl instanceof HTMLInputElement)) {
      sectionTitleInputEl.contentEditable = "true";
      sectionTitleInputEl.removeAttribute("aria-readonly");
    }

    try {
      const api = await ensureTiptapEditor();
      if (sectionEditorEl.dataset.renderToken !== renderToken) return;
      tipTapSuppressDraftCache = true;
      try {
        const draft = tipTapDraftBySection[sid];
        const sourceHasTable = (blocks || []).some(
          (item) =>
            (item?.in_table === true || item?.in_table === 1 || item?.in_table === "true") &&
            Number(item?.table_index) >= 0 &&
            Number(item?.row_index) >= 0 &&
            Number(item?.cell_index) >= 0
        );
        const draftHasTable = /<table[\s>]/i.test(String(draft?.html || ""));
        // Old drafts wrapped every "1. …" line in its own <ol>, so the editor showed
        // "1." for every item and saves wrote every ref as "1.". Rebuild those from source.
        const draftBrokenSingletonLists = (() => {
          const html = String(draft?.html || "");
          const olCount = (html.match(/<ol\b/gi) || []).length;
          const liCount = (html.match(/<li\b/gi) || []).length;
          return olCount >= 3 && liCount >= 3 && olCount >= Math.floor(liCount * 0.8);
        })();
        if (draft?.html && (!sourceHasTable || draftHasTable) && !draftBrokenSingletonLists) {
          // Always keep the outline label for the selected section; drafts own body only.
          api.setHtml(draft.html);
        } else {
          // Rebuild from blocks when a stale draft flattened real tables into paragraphs.
          api.setContentFromBlocks(blocks, { resolveImageUrl: resolveEditorImageUrl });
          if (sourceHasTable || draftBrokenSingletonLists) delete tipTapDraftBySection[sid];
        }
        setSectionTitleText(outlineDisplayLabel(node));
      } finally {
        tipTapSuppressDraftCache = false;
      }
      if (sectionEditorEl.dataset.renderToken !== renderToken) return;
      tipTapContentSectionId = sid;
      wordDocumentMode = false;
      sectionEditorDirty = false;
      sectionEditorLastSavedText = api.getText() || "";
      markEditorBaseline();
      if (sectionAutosaveStatusEl) sectionAutosaveStatusEl.textContent = "Ready to edit";
    } catch (error) {
      console.error("[rewrite-workspace] TipTap init failed:", error);
      // Last-resort plain HTML so the workspace remains usable offline.
      tipTapContentSectionId = sid;
      sectionEditorEl.innerHTML = sectionBodyToHtml(blocks) || "<p><br></p>";
      sectionEditorEl.contentEditable = "true";
      setStatus(error?.message || "TipTap editor unavailable; using basic editor.", true);
      markEditorBaseline();
    }
  }

  function renderSectionEditor(sectionId) {
    renderSectionWorkspace(sectionId).catch((error) => {
      setStatus(error?.message || "Could not load section editor.", true);
    });
  }

  function collectSectionEditorBlocks() {
    if (tipTapApi) return tipTapApi.getContentBlocks();
    return collectBlocksFromRoot(sectionEditorEl);
  }

  function invalidateWordDocumentEditor() {
    // Kept for Accept/structure hooks; TipTap drafts are refreshed from blocks instead.
    wordDocumentEditorLoaded = false;
    wordDocumentForceReload = true;
    wordDocumentEditorToken = "";
    const sid = String(activeSectionId || "").trim();
    if (sid) delete tipTapDraftBySection[sid];
  }

  async function saveSectionEditorContent({ immediate = false } = {}) {
    const sectionId = String(activeSectionId || editingSectionId || "").trim();
    if (!sectionId || !sectionEditorEl) return true;
    if (!sectionEditorDirty) return true;
    if (sectionEditorSaveInFlight) {
      await sectionEditorSaveInFlight;
      if (!sectionEditorDirty && !immediate) return true;
    }
    const heading = (() => {
      let value = sectionTitleText();
      const node = sectionHeadingNode(sectionId);
      const number = String(node?.number || "").trim();
      if (number && value.toLowerCase().startsWith(number.toLowerCase())) {
        value = value.slice(number.length).replace(/^[\s.:\-–—]+/, "").trim();
      }
      // Prefer pure heading text for persistence; display label stays synchronized via outline.
      if (!value) value = String(node?.heading || "").trim();
      return value;
    })();
    const payload = {
      section_id: sectionId,
      heading,
      content_blocks: collectSectionEditorBlocks(),
    };
    if (sectionAutosaveStatusEl) sectionAutosaveStatusEl.textContent = "Saving…";
    const savePromise = (async () => {
      const response = await fetchJson(`/rewrite/session/${sessionId}/section/content`, {
        method: "POST",
        body: JSON.stringify(payload),
      });
      session.meta = { ...(session.meta || {}), outline_nodes: response.outline_nodes || session?.meta?.outline_nodes || [] };
      if (Array.isArray(response.section_map)) session.section_map = response.section_map;
      if (response.preview_document?.paragraphs) {
        session.preview_document = response.preview_document;
      }
      if (Array.isArray(response.preview_blocks)) previewBlocks = response.preview_blocks;
      previewPdfUrl = response.preview_pdf_url || previewPdfUrl;
      previewDocxUrl = response.preview_docx_url || previewDocxUrl;
      previewPdfReady = Boolean(response.preview_pdf_ready);
      markEditorBaseline();
      const node = sectionHeadingNode(sectionId);
      if (node && document.activeElement !== sectionTitleInputEl) {
        setSectionTitleText(outlineDisplayLabel(node));
        sectionEditorBaselineHeading = sectionTitleText();
      }
      renderSections();
      if (sectionAutosaveStatusEl) sectionAutosaveStatusEl.textContent = "Saved";
      markPreviewStale("Structure updated. Click Generate to rebuild Preview.");
      return true;
    })();
    sectionEditorSaveInFlight = savePromise.finally(() => {
      if (sectionEditorSaveInFlight === savePromise) sectionEditorSaveInFlight = null;
    });
    return sectionEditorSaveInFlight;
  }

  function scheduleSectionEditorAutosave() {
    if (sectionAutosaveStatusEl) sectionAutosaveStatusEl.textContent = sectionEditorDirty ? "Saving…" : "Saved";
    if (sectionEditorAutosaveTimer) window.clearTimeout(sectionEditorAutosaveTimer);
    sectionEditorAutosaveTimer = window.setTimeout(() => {
      sectionEditorAutosaveTimer = null;
      saveSectionEditorContent({ immediate: true }).catch((error) => {
        if (sectionAutosaveStatusEl) sectionAutosaveStatusEl.textContent = "Save failed";
        setStatus(error?.message || "Could not save section edits.", true);
      });
    }, 450);
  }

  function plainTextToEditorHtml(text) {
    const normalized = String(text || "").replace(/\r\n/g, "\n").trim();
    if (!normalized) return "<p></p>";

    const lines = normalized.split("\n");
    const parts = [];
    let paragraph = [];
    let listType = "";
    let listItems = [];
    let tableRows = [];

    const flushParagraph = () => {
      if (!paragraph.length) return;
      const body = escapeHtml(paragraph.join(" ").trim()).replace(/\n/g, "<br>");
      if (body) parts.push(`<p>${body}</p>`);
      paragraph = [];
    };
    const flushList = () => {
      if (!listItems.length) return;
      const tag = listType === "ol" ? "ol" : "ul";
      parts.push(
        `<${tag}>${listItems.map((item) => `<li>${escapeHtml(item)}</li>`).join("")}</${tag}>`
      );
      listItems = [];
      listType = "";
    };
    const flushTable = () => {
      if (!tableRows.length) return;
      const rows = tableRows.filter((row) => !/^[\s|:\-]+$/.test(row.join("")));
      if (!rows.length) {
        tableRows = [];
        return;
      }
      const htmlRows = rows
        .map((cells, index) => {
          const tag = index === 0 ? "th" : "td";
          return `<tr>${cells.map((cell) => `<${tag}>${escapeHtml(cell)}</${tag}>`).join("")}</tr>`;
        })
        .join("");
      parts.push(`<table class="word-table section-doc-table"><tbody>${htmlRows}</tbody></table>`);
      tableRows = [];
    };

    for (const rawLine of lines) {
      const line = String(rawLine || "").trimEnd();
      const trimmed = line.trim();
      if (!trimmed) {
        flushParagraph();
        flushTable();
        // Keep the current list open across blank lines so LLM output like
        // "1. …\n\n1. …\n\n1. …" becomes one ordered list (1, 2, 3), not three "1."s.
        continue;
      }

      const bullet = trimmed.match(/^\s*[-*•]\s+(.+)$/);
      const numbered = trimmed.match(/^\s*\d+[.)]\s+(.+)$/);
      const isTableRow = /^\|(.+)\|$/.test(trimmed) || (trimmed.includes("|") && trimmed.split("|").length >= 3);

      if (isTableRow) {
        flushParagraph();
        flushList();
        const cells = trimmed
          .replace(/^\|/, "")
          .replace(/\|$/, "")
          .split("|")
          .map((cell) => cell.trim());
        tableRows.push(cells);
        continue;
      }

      if (bullet || numbered) {
        flushParagraph();
        flushTable();
        const nextType = numbered ? "ol" : "ul";
        if (listType && listType !== nextType) flushList();
        listType = nextType;
        listItems.push((bullet || numbered)[1].trim());
        continue;
      }

      flushList();
      flushTable();
      paragraph.push(trimmed);
    }

    flushParagraph();
    flushList();
    flushTable();
    return parts.join("") || "<p></p>";
  }

  async function enhanceSelectedSection(sectionId, { userInstruction = "" } = {}) {
    const sid = String(sectionId || "").trim();
    if (!sid) return null;
    const instruction = String(userInstruction || aiEnhancePromptBySection[sid] || "").trim();
    if (!instruction) {
      setStatus("Describe how this section should be improved before enhancing.", true);
      return null;
    }
    aiEnhancePromptBySection[sid] = instruction;
    sectionAnalysisInFlightId = sid;
    renderActionToolbar(sid, activeParagraphIds);
    const draftPayload =
      isEditorEditableForActiveSection() && String(activeSectionId || "") === sid
        ? {
            draft_heading: sectionTitleText(),
            draft_content_blocks: collectSectionEditorBlocks(),
          }
        : {};
    try {
      const response = await fetchJson(`/rewrite/session/${sessionId}/section/enhance`, {
        method: "POST",
        body: JSON.stringify({
          section_id: sid,
          user_instruction: instruction,
          ...draftPayload,
        }),
      });
      if (sectionAnalysisInFlightId !== sid) return null;
      const contentText = String(response?.content_text || "").trim();
      if (!contentText) {
        throw new Error("AI Enhance returned no updated content.");
      }
      await ensureTiptapEditor();
      const beforeHtml = tipTapApi?.getHtml?.() || "";
      const beforeText = collectSectionEditorBlocks()
        .map((block) => String(block?.text || "").trim())
        .filter(Boolean)
        .join("\n\n");
      pendingEnhanceBeforeHtmlBySection[sid] = beforeHtml;
      pendingEnhanceBySection[sid] = {
        before_text: beforeText || "(empty section)",
        after_text: contentText,
        user_instruction: instruction,
      };
      // Keep the editor on the original text until Apply so Before/After stay accurate.
      setStatus("Review the Before / After suggestion below, then Apply or Cancel.");
      return response;
    } catch (error) {
      if (sectionAnalysisInFlightId === sid) {
        setStatus(error?.message || "Section enhancement failed.", true);
      }
      throw error;
    } finally {
      if (sectionAnalysisInFlightId === sid) sectionAnalysisInFlightId = "";
      if (String(activeSectionId || "") === sid) renderActionToolbar(sid, activeParagraphIds);
    }
  }

  async function applyPendingEnhance(sectionId) {
    const sid = String(sectionId || "").trim();
    const pending = pendingEnhanceBySection[sid];
    if (!pending) return;
    await ensureTiptapEditor();
    tipTapApi.setHtml(plainTextToEditorHtml(String(pending.after_text || "")));
    sectionEditorDirty = true;
    cacheActiveTiptapDraft();
    await saveSectionEditorContent({ immediate: true });
    delete pendingEnhanceBySection[sid];
    delete pendingEnhanceBeforeHtmlBySection[sid];
    renderActionToolbar(sid, activeParagraphIds);
    markPreviewStale("AI changes saved. Click Generate to update Preview.");
    setStatus("AI suggestion applied and saved. Click Generate to update Preview.");
  }

  async function cancelPendingEnhance(sectionId) {
    const sid = String(sectionId || "").trim();
    const beforeHtml = pendingEnhanceBeforeHtmlBySection[sid];
    await ensureTiptapEditor();
    if (beforeHtml != null) {
      tipTapApi.setHtml(beforeHtml);
    }
    sectionEditorDirty = false;
    cacheActiveTiptapDraft();
    delete pendingEnhanceBySection[sid];
    delete pendingEnhanceBeforeHtmlBySection[sid];
    renderActionToolbar(sid, activeParagraphIds);
    setStatus("AI suggestion discarded.");
  }

  async function analyzeSelectedSection(sectionId, { force = false, userInstruction = "" } = {}) {
    const sid = String(sectionId || "").trim();
    if (!sid) return null;
    const instruction = String(userInstruction || aiEnhancePromptBySection[sid] || "").trim();
    if (!instruction) {
      setStatus("Describe how this section should be improved before enhancing.", true);
      return null;
    }
    aiEnhancePromptBySection[sid] = instruction;
    sectionAnalysisInFlightId = sid;
    renderActionToolbar(sid, activeParagraphIds);
    const draftPayload =
      isEditorEditableForActiveSection() && String(activeSectionId || "") === sid
        ? {
            draft_heading: sectionTitleText(),
            draft_content_blocks: collectSectionEditorBlocks(),
          }
        : {};
    try {
      const response = await fetchJson(`/rewrite/session/${sessionId}/section/analyze`, {
        method: "POST",
        body: JSON.stringify({
          section_id: sid,
          force: true,
          user_instruction: instruction,
          ...draftPayload,
        }),
      });
      if (sectionAnalysisInFlightId !== sid) return null;
      sectionAnalysisCache[sid] = { ...response, user_instruction: instruction };
      aiEnhanceResultsVisible = true;
      session.meta = {
        ...(session.meta || {}),
        selected_section_id: sid,
        ai_section_analysis_cache: {
          ...((session.meta || {}).ai_section_analysis_cache || {}),
          [sid]: sectionAnalysisCache[sid],
        },
      };
      renderActionToolbar(sid, activeParagraphIds);
      if (response?.llm_error && !response?.llm_used) {
        setStatus(`AI Enhancement: ${response.llm_error}`, true);
      }
      return response;
    } catch (error) {
      if (sectionAnalysisInFlightId === sid) {
        sectionAnalysisCache[sid] = {
          section_id: sid,
          document_type: "Unknown",
          suggested_actions: [],
          recommendations: [],
          message: error?.message || "Section analysis failed.",
          llm_used: false,
          llm_error: error?.message || "Section analysis failed.",
          user_instruction: instruction,
          _error: true,
        };
        aiEnhanceResultsVisible = true;
        renderActionToolbar(sid, activeParagraphIds);
      }
      throw error;
    } finally {
      if (sectionAnalysisInFlightId === sid) sectionAnalysisInFlightId = "";
      if (String(activeSectionId || "") === sid) renderActionToolbar(sid, activeParagraphIds);
    }
  }

  function pendingSectionAiSuggestions(analysis) {
    const rows = analysis?.suggested_actions || analysis?.recommendations || [];
    return (rows || []).filter((item) => {
      if (!item || typeof item !== "object") return false;
      const status = String(item.status || "pending").toLowerCase();
      return status === "pending" && String(item.suggestion_id || "").trim();
    });
  }

  async function runSectionSuggestionAction(sectionId, action, suggestionId = null) {
    const payload = await fetchJson(`/rewrite/session/${sessionId}/section/suggestion`, {
      method: "POST",
      body: JSON.stringify({
        section_id: sectionId,
        action,
        suggestion_id: suggestionId,
      }),
    });
    sectionAnalysisCache[String(sectionId)] = payload;
    session.meta = {
      ...(session.meta || {}),
      ai_section_analysis_cache: {
        ...((session.meta || {}).ai_section_analysis_cache || {}),
        [String(sectionId)]: payload,
      },
    };
    if (Array.isArray(payload.preview_blocks)) {
      previewBlocks = payload.preview_blocks;
    }
    if (payload.preview_document?.paragraphs) {
      session.preview_document = payload.preview_document;
    }
    if ((payload.applied_suggestion_ids || []).length) {
      delete tipTapDraftBySection[String(sectionId)];
      markPreviewStale("AI suggestion applied. Click Generate to rebuild Preview.");
      if (String(activeSectionId || "") === String(sectionId || "")) {
        await renderSectionWorkspace(sectionId);
      }
    }
    renderSections();
    renderActionToolbar(sectionId, activeParagraphIds);
    return payload;
  }

  function sectionInsertLabel(action) {
    if (action === "insert_above") return "Insert Section Above";
    if (action === "insert_below") return "Insert Section Below";
    if (action === "add_subsection") return "Add Subsection";
    return "Insert Section";
  }

  function execEditorCommand(command, value = null) {
    if (!newSectionEditorEl) return;
    newSectionEditorEl.focus();
    document.execCommand(command, false, value);
  }

  function insertEditorHtml(html) {
    if (!newSectionEditorEl) return;
    newSectionEditorEl.focus();
    document.execCommand("insertHTML", false, html);
  }

  function readFileAsDataUrl(file) {
    return new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(String(reader.result || ""));
      reader.onerror = () => reject(reader.error || new Error("Could not read file."));
      reader.readAsDataURL(file);
    });
  }

  async function insertImageFileIntoEditor(file) {
    if (!file || !String(file.type || "").startsWith("image/")) return;
    const dataUrl = await readFileAsDataUrl(file);
    insertEditorHtml(`<p><img src="${escapeHtml(dataUrl)}" alt="Inserted image"></p>`);
  }

  function collectNewSectionBlocks() {
    if (!newSectionEditorEl) return [];
    const blocks = [];
    const children = Array.from(newSectionEditorEl.childNodes || []);
    const pushText = (text, type = "paragraph") => {
      const value = String(text || "").replace(/\s+\n/g, "\n").trim();
      if (value) blocks.push({ type, text: value });
    };
    for (const node of children) {
      if (node.nodeType === Node.TEXT_NODE) {
        pushText(node.textContent || "", "paragraph");
        continue;
      }
      if (!(node instanceof HTMLElement)) continue;
      const tag = node.tagName.toLowerCase();
      if (tag === "img") {
        blocks.push({
          type: "image",
          data_url: String(node.getAttribute("src") || ""),
          caption: String(node.getAttribute("alt") || "").trim(),
        });
        continue;
      }
      if (tag === "table") {
        const rows = Array.from(node.querySelectorAll("tr")).map((tr) =>
          Array.from(tr.querySelectorAll("th,td"))
            .map((cell) => String(cell.textContent || "").replace(/\s+/g, " ").trim())
            .filter(Boolean)
        );
        const tableText = rows
          .filter((row) => row.length)
          .map((row) => `| ${row.join(" | ")} |`)
          .join("\n");
        pushText(tableText, "table");
        continue;
      }
      if (tag === "ul" || tag === "ol") {
        const listType = tag === "ul" ? "bullet" : "numbered";
        Array.from(node.querySelectorAll(":scope > li")).forEach((li, idx) => {
          const text = String(li.textContent || "").replace(/\s+/g, " ").trim();
          if (!text) return;
          pushText(listType === "bullet" ? `• ${text}` : `${idx + 1}. ${text}`, "list_item");
        });
        continue;
      }
      if (tag === "pre" || tag === "code") {
        pushText(String(node.textContent || ""), "code");
        continue;
      }
      if (tag === "figure") {
        const img = node.querySelector("img");
        if (img) {
          const caption = String(node.querySelector("figcaption")?.textContent || "").trim();
          blocks.push({
            type: "image",
            data_url: String(img.getAttribute("src") || ""),
            caption,
          });
        }
        continue;
      }
      const html = node.innerHTML || "";
      const text = String(node.textContent || "").trim();
      if (html && /<(b|strong|i|em|u|a|span|sup|sub)\b/i.test(html)) {
        blocks.push({ type: "paragraph", html, text });
      } else {
        pushText(text, "paragraph");
      }
    }
    return blocks;
  }

  function openNewSectionDialog(action) {
    pendingSectionInsertAction = action;
    if (!newSectionDialog) return;
    if (newSectionModeEl) newSectionModeEl.textContent = sectionInsertLabel(action);
    if (newSectionTitleEl) newSectionTitleEl.value = "New Section";
    if (newSectionEditorEl) {
      newSectionEditorEl.innerHTML = "<p></p>";
    }
    newSectionDialog.showModal();
    window.setTimeout(() => newSectionTitleEl?.focus(), 0);
  }

  function closeNewSectionDialog() {
    pendingSectionInsertAction = null;
    if (newSectionDialog?.open) newSectionDialog.close();
  }

  function ensureDraftMenu() {
    if (outlineDraftMenuEl) return outlineDraftMenuEl;
    const menu = document.createElement("div");
    menu.className = "draft-menu";
    menu.hidden = true;
    menu.innerHTML = `
      <div class="draft-menu-title">Draft</div>
      <div class="draft-menu-divider"></div>
      <button type="button" data-action="insert_above">Insert Section Above</button>
      <button type="button" data-action="insert_below">Insert Section Below</button>
      <button type="button" data-action="add_subsection">Add Subsection</button>
      <div class="draft-menu-divider"></div>
      <button type="button" data-action="rename">Rename Section</button>
      <button type="button" data-action="delete">Delete Section</button>
      <div class="draft-menu-divider"></div>
      <button type="button" data-action="move_up">Move Section Up</button>
      <button type="button" data-action="move_down">Move Section Down</button>
    `;
    document.body.appendChild(menu);
    menu.addEventListener("click", async (event) => {
      const button = event.target.closest("button[data-action]");
      if (!button) return;
      const action = String(button.dataset.action || "");
      hideDraftMenu();
      try {
        await runDraftAction(action);
      } catch (error) {
        const message =
          (error && typeof error === "object" && "message" in error && String(error.message)) ||
          "Could not update document structure.";
        setStatus(message);
      }
    });
    outlineDraftMenuEl = menu;
    window.addEventListener("click", (event) => {
      if (!outlineDraftMenuEl || outlineDraftMenuEl.hidden) return;
      if (
        event.target.closest(".draft-menu") ||
        event.target.closest(".outline-draft-btn")
      ) {
        return;
      }
      hideDraftMenu();
    });
    return menu;
  }

  function showDraftMenu(anchorEl) {
    const menu = ensureDraftMenu();
    const rect = anchorEl.getBoundingClientRect();
    menu.style.left = `${Math.max(8, Math.round(rect.right - 180))}px`;
    menu.style.top = `${Math.round(rect.bottom + 6)}px`;
    menu.hidden = false;
  }

  function hideDraftMenu() {
    if (outlineDraftMenuEl) outlineDraftMenuEl.hidden = true;
  }

  async function runDraftAction(action, options = {}) {
    if (!activeSectionId) return;
    const insertAction = action === "insert_above" || action === "insert_below" || action === "add_subsection";
    if (insertAction && !options.fromAuthoringDialog) {
      openNewSectionDialog(action);
      return;
    }
    const payload = { action, section_id: activeSectionId };
    if (insertAction) {
      payload.heading = String(options.heading || "").trim() || "New Section";
      payload.content_blocks = Array.isArray(options.contentBlocks) ? options.contentBlocks : [];
    }
    const selectedNode = outlineNodeById(activeSectionId);
    console.info("[Draft action]", {
      selected_section_id: activeSectionId,
      selected_heading: selectedNode?.heading || "",
      selected_section_number: selectedNode?.number || "",
      operation_requested: action,
    });
    if (action === "rename") {
      const current = outlineNodeById(activeSectionId);
      const value = window.prompt("Rename section heading", String(current?.heading || ""));
      if (value === null) return;
      payload.heading = String(value || "").trim();
      if (!payload.heading) return;
    }
    if (action === "delete") {
      const ok = window.confirm("Delete this section and all of its subsections?");
      if (!ok) return;
    }
    setStatus("Updating document structure…");
    let response = null;
    try {
      response = await fetchJson(`/rewrite/session/${sessionId}/structure`, {
        method: "POST",
        body: JSON.stringify(payload),
      });
    } catch (error) {
      console.error("[Draft action failed]", {
        selected_section_id: activeSectionId,
        operation_requested: action,
        error,
      });
      const detailPayload =
        error && typeof error === "object" && "detail" in error ? error.detail : null;
      const detailText =
        typeof detailPayload === "string"
          ? detailPayload
          : detailPayload
            ? JSON.stringify(detailPayload)
            : "";
      const detail =
        detailText ||
        (error && typeof error === "object" && "message" in error && String(error.message)) ||
        "Could not update document structure.";
      setStatus(detail);
      throw error;
    }
    outlineUsesPreview = true;
    session.meta = { ...(session.meta || {}), outline_nodes: response.outline_nodes || [] };
    if (Array.isArray(response.section_map)) {
      session.section_map = response.section_map;
    }
    if (Array.isArray(response.selected_section_ids)) {
      session.selected_section_ids = response.selected_section_ids;
    }
    if (response.selected_section_id) {
      session.selected_section_id = String(response.selected_section_id);
    }
    if (Array.isArray(response.preview_blocks)) {
      previewBlocks = response.preview_blocks;
    }
    if (response.preview_document?.paragraphs) {
      session.preview_document = response.preview_document;
    }
    previewPdfUrl = response.preview_pdf_url || previewPdfUrl;
    previewDocxUrl = response.preview_docx_url || previewDocxUrl;
    previewPdfReady = Boolean(response.preview_pdf_ready);
    activeSectionId = String(response.selected_section_id || response.active_outline_id || activeSectionId || "");
    activeOutlineId = activeSectionId;
    const activeNode = outlineNodeById(activeSectionId);
    if (activeNode) {
      activeSectionId = String(activeNode.section_id || activeSectionId || "");
      activeParagraphIds = activeNode.paragraph_id ? [String(activeNode.paragraph_id)] : [];
    }
    console.info("[Draft action result]", {
      selected_section_id: activeSectionId,
      selected_heading: activeNode?.heading || "",
      selected_section_number: activeNode?.number || "",
      operation_requested: action,
      operation_result: "ok",
    });
    renderSections();
    renderActionToolbar(activeSectionId, activeParagraphIds);
    highlightOriginalTargets(activeParagraphIds, {
      scroll: true,
      searchText: outlineSearchText(activeNode, activeParagraphIds[0] || ""),
    });
    invalidateWordDocumentEditor();
    renderSectionWorkspace(activeSectionId);
    markPreviewStale("Structure updated. Click Generate to rebuild Preview.");
    setStatus("Structure updated. Click Generate to rebuild Preview.");
  }

  function renderSections() {
    const nodes = outlineNodesForDisplay();
    if (!nodes.length) {
      sectionsListEl.innerHTML = `<p class="dialog-meta">No sections found.</p>`;
      return;
    }
    const templateNodes = nodes.filter((node) => node?.template_only || node?.source === "template");
    const manuscriptNodes = nodes.filter((node) => {
      const source = String(node?.source || node?.kind || "");
      return !node?.template_only && source !== "template";
    });

    const renderNode = (node) => {
      const nodeId = String(node.section_id || node.id || "");
      const isActive = String(activeSectionId || "") === nodeId;
      const depth = outlineDepth(node);
      const label =
        String(node.source_text || "").replace(/\s+/g, " ").trim() ||
        `${String(node.number || "").trim()} ${String(node.heading || "").trim()}`.trim();
      let badge = "";
      if (node?.template_only || node?.source === "template") {
        badge = `<span class="outline-badge outline-badge--template">Template</span>`;
      } else if (depth > 0) {
        badge = `<span class="outline-badge outline-badge--sub">Sub</span>`;
      }
      const draft = isActive
        ? `<button type="button" class="outline-draft-btn" data-node-id="${escapeHtml(nodeId)}">Draft</button>`
        : "";
      const hasChildren = outlineNodesFlat().some(
        (item) => isChildOutlineNode(item) && String(item.parent_id || "") === nodeId
      );
      const isExpanded = hasChildren && isOutlineParentExpanded(nodeId);
      const toggle = hasChildren
        ? `<button type="button" class="outline-toggle" data-outline-toggle="${escapeHtml(nodeId)}" aria-expanded="${isExpanded ? "true" : "false"}" title="${isExpanded ? "Collapse subsections" : "Expand subsections"}">${isExpanded ? "▾" : "▸"}</button>`
        : `<span class="outline-toggle-placeholder"></span>`;
      const rowClass = [
        "outline-row",
        isActive ? "active" : "",
        node?.template_only ? "outline-row--template" : "",
        depth > 0 ? "outline-row--sub" : "",
        hasChildren ? "outline-row--parent" : "",
        isExpanded ? "is-expanded" : "",
      ]
        .filter(Boolean)
        .join(" ");
      return `
            <div class="outline-node" data-node-id="${escapeHtml(nodeId)}">
              <div class="${rowClass}" style="--outline-depth:${depth}" data-node-select="${escapeHtml(nodeId)}">
                ${toggle}
                <span class="outline-label">${escapeHtml(label || "Untitled Section")}${badge}</span>
                ${draft}
              </div>
            </div>
          `;
    };

    const groupHtml = (title, groupNodes) => {
      if (!groupNodes.length) return "";
      return `<div class="outline-group">
            <div class="outline-group-title">${escapeHtml(title)}</div>
            ${groupNodes.map(renderNode).join("")}
         </div>`;
    };

    sectionsListEl.innerHTML = `<div class="outline-tree">
      <div class="outline-group">
        <div class="outline-group-title">Document</div>
        ${manuscriptNodes.map(renderNode).join("") || `<p class="dialog-meta">No manuscript sections.</p>`}
      </div>
      ${groupHtml("New from template", templateNodes)}
    </div>`;
    sectionsListEl.querySelectorAll("[data-node-select]").forEach((row) => {
      row.addEventListener("click", (event) => {
        if (event.target.closest(".outline-draft-btn")) return;
        if (event.target.closest("[data-outline-toggle]")) return;
        const node = outlineNodeById(row.dataset.nodeSelect || "");
        if (node) {
          selectOutlineNode(node).catch((error) => {
            setStatus(error?.message || "Could not switch section.", true);
          });
        }
      });
    });
    sectionsListEl.querySelectorAll("[data-outline-toggle]").forEach((btn) => {
      btn.addEventListener("click", (event) => {
        event.preventDefault();
        event.stopPropagation();
        const nodeId = String(btn.getAttribute("data-outline-toggle") || "");
        if (!nodeId) return;
        if (outlineCollapsedParentIds.has(nodeId)) outlineCollapsedParentIds.delete(nodeId);
        else outlineCollapsedParentIds.add(nodeId);
        renderSections();
      });
    });
    sectionsListEl.querySelectorAll(".outline-draft-btn").forEach((btn) => {
      btn.addEventListener("click", (event) => {
        event.stopPropagation();
        const nodeId = String(btn.dataset.nodeId || "");
        if (!nodeId) return;
        if (String(activeSectionId || "") !== nodeId) {
          const node = outlineNodeById(nodeId);
          if (node) {
            selectOutlineNode(node).catch((error) => {
              setStatus(error?.message || "Could not switch section.", true);
            });
          }
        }
        showDraftMenu(btn);
      });
    });
    if (!activeSectionId) {
      const first = manuscriptNodes[0] || templateNodes[0] || firstNavigationItem();
      if (first) {
        selectOutlineNode(first).catch(() => null);
      }
    }
  }

  function previewHeaderFooterBands() {
    return { headerHtml: "", footerHtml: "" };
  }

  async function persistSelectedSection(sectionId, node = null) {
    const sid = String(sectionId || "").trim();
    if (!sid || !sessionId) return;
    session.selected_section_id = sid;
    session.meta = { ...(session.meta || {}), selected_section_id: sid, outline_active_id: sid };
    try {
      const response = await fetchJson(`/rewrite/session/${sessionId}/structure/select`, {
        method: "POST",
        body: JSON.stringify({ section_id: sid }),
      });
      if (response?.selected_section_id) {
        session.selected_section_id = String(response.selected_section_id);
      }
    } catch (error) {
      console.warn("[Draft selection persist failed]", {
        selected_section_id: sid,
        selected_heading: node?.heading || "",
        selected_section_number: node?.number || "",
        error,
      });
    }
  }

  sectionEditorToolbarEl?.addEventListener("click", async (event) => {
    const button = event.target.closest("button");
    if (!button || !sectionEditorEl) return;
    if (!isEditorEditableForActiveSection()) return;
    const command = String(button.dataset.cmd || "").trim();
    const action = String(button.dataset.action || "").trim();
    sectionEditorEl.focus();
    if (command) {
      document.execCommand(command, false, null);
      sectionEditorDirty = true;
      scheduleSectionEditorAutosave();
      return;
    }
    if (action === "insertTable") {
      document.execCommand(
        "insertHTML",
        false,
        "<table><tr><th>Column 1</th><th>Column 2</th></tr><tr><td>Value</td><td>Value</td></tr></table><p><br></p>"
      );
    } else if (action === "insertLink") {
      const url = window.prompt("Enter URL", "https://");
      if (url) document.execCommand("createLink", false, url);
    } else if (action === "insertImage") {
      sectionEditorImageInputEl?.click();
      return;
    } else if (action === "undo") {
      document.execCommand("undo", false, null);
    } else if (action === "redo") {
      document.execCommand("redo", false, null);
    }
    sectionEditorDirty = true;
    scheduleSectionEditorAutosave();
  });

  sectionEditorEl?.addEventListener("input", () => {
    if (tipTapApi) return;
    if (!isEditorEditableForActiveSection()) return;
    sectionEditorDirty = true;
    sectionEditorEl.classList.add("manual-edit");
    if (sectionAutosaveStatusEl) sectionAutosaveStatusEl.textContent = "Unsaved changes";
    scheduleSectionEditorAutosave();
  });

  sectionTitleInputEl?.addEventListener("input", () => {
    if (!isEditorEditableForActiveSection()) return;
    sectionEditorDirty = true;
    if (sectionAutosaveStatusEl) sectionAutosaveStatusEl.textContent = "Unsaved changes";
    scheduleSectionEditorAutosave();
    cacheActiveTiptapDraft();
  });

  const flushSectionEditorOnBlur = (event) => {
    if (!isEditorEditableForActiveSection() || !sectionEditorDirty) return;
    const next = event?.relatedTarget;
    if (next && sectionWorkspaceEditorEl?.contains(next)) return;
    if (sectionEditorAutosaveTimer) {
      window.clearTimeout(sectionEditorAutosaveTimer);
      sectionEditorAutosaveTimer = null;
    }
    cacheActiveTiptapDraft();
    saveSectionEditorContent({ immediate: true }).catch((error) => {
      if (sectionAutosaveStatusEl) sectionAutosaveStatusEl.textContent = "Save failed";
      setStatus(error?.message || "Could not save section edits.", true);
    });
  };

  sectionEditorEl?.addEventListener("blur", (event) => {
    if (tipTapApi) return;
    flushSectionEditorOnBlur(event);
  });
  sectionTitleInputEl?.addEventListener("blur", flushSectionEditorOnBlur);

  sectionEditorEl?.addEventListener("paste", async (event) => {
    if (tipTapApi) return;
    if (!isEditorEditableForActiveSection()) return;
    const items = Array.from(event.clipboardData?.items || []);
    const imageItem = items.find((item) => String(item.type || "").startsWith("image/"));
    if (!imageItem) return;
    event.preventDefault();
    const file = imageItem.getAsFile();
    if (!file) return;
    try {
      const dataUrl = await readFileAsDataUrl(file);
      document.execCommand("insertHTML", false, `<figure><img src="${escapeHtml(dataUrl)}" alt="Pasted image"></figure>`);
      sectionEditorDirty = true;
      scheduleSectionEditorAutosave();
    } catch (error) {
      setStatus(error?.message || "Could not paste image.");
    }
  });

  sectionEditorEl?.addEventListener("drop", async (event) => {
    if (tipTapApi) return;
    if (!isEditorEditableForActiveSection()) return;
    const files = Array.from(event.dataTransfer?.files || []);
    const images = files.filter((file) => String(file.type || "").startsWith("image/"));
    if (!images.length) return;
    event.preventDefault();
    for (const file of images) {
      try {
        const dataUrl = await readFileAsDataUrl(file);
        document.execCommand("insertHTML", false, `<figure><img src="${escapeHtml(dataUrl)}" alt="Dropped image"></figure>`);
      } catch (error) {
        setStatus(error?.message || "Could not drop image.");
      }
    }
    sectionEditorDirty = true;
    scheduleSectionEditorAutosave();
  });

  sectionEditorImageInputEl?.addEventListener("change", async () => {
    if (!isEditorEditableForActiveSection()) return;
    const files = Array.from(sectionEditorImageInputEl.files || []);
    for (const file of files) {
      try {
        const dataUrl = await readFileAsDataUrl(file);
        if (tipTapApi) {
          tipTapApi.chain().focus().setImage({ src: dataUrl, alt: file.name || "Uploaded image" }).run();
        } else {
          sectionEditorEl?.focus();
          document.execCommand(
            "insertHTML",
            false,
            `<figure><img src="${escapeHtml(dataUrl)}" alt="Uploaded image"></figure>`
          );
        }
      } catch (error) {
        setStatus(error?.message || "Could not insert image.");
      }
    }
    sectionEditorImageInputEl.value = "";
    sectionEditorDirty = true;
    scheduleSectionEditorAutosave();
    cacheActiveTiptapDraft();
  });

  tiptapToolsTriggerEl?.addEventListener("click", (event) => {
    event.preventDefault();
    event.stopPropagation();
    if (tiptapToolsTriggerEl.disabled) return;
    const nextOpen = !(tiptapToolsDropdownEl?.classList.contains("is-open"));
    setTiptapToolsOpen(nextOpen);
  });

  document.addEventListener("click", (event) => {
    if (!tiptapToolsDropdownEl?.classList.contains("is-open")) return;
    if (tiptapToolsDropdownEl.contains(event.target)) return;
    closeTiptapToolsMenu();
  });

  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape") closeTiptapToolsMenu();
  });

  tiptapToolbarEl?.addEventListener("click", (event) => {
    const button = event.target.closest("button[data-tip]");
    if (!button || !tipTapApi || !isEditorEditableForActiveSection()) return;
    const action = String(button.getAttribute("data-tip") || "");
    const chain = tipTapApi.chain().focus();
    if (action === "bold") chain.toggleBold().run();
    else if (action === "italic") chain.toggleItalic().run();
    else if (action === "underline") chain.toggleUnderline().run();
    else if (action === "heading2") chain.toggleHeading({ level: 2 }).run();
    else if (action === "bullet") chain.toggleBulletList().run();
    else if (action === "ordered") chain.toggleOrderedList().run();
    else if (action === "checklist") chain.toggleTaskList().run();
    else if (action === "table") chain.insertTable({ rows: 3, cols: 3, withHeaderRow: true }).run();
    else if (action === "addRow") chain.addRowAfter().run();
    else if (action === "addCol") chain.addColumnAfter().run();
    else if (action === "hr") chain.setHorizontalRule().run();
    else if (action === "image") {
      closeTiptapToolsMenu();
      sectionEditorImageInputEl?.click();
      return;
    }
    sectionEditorDirty = true;
    scheduleSectionEditorAutosave();
    cacheActiveTiptapDraft();
    closeTiptapToolsMenu();
  });

  sectionEditorFindInputEl?.addEventListener("change", () => {
    const query = String(sectionEditorFindInputEl.value || "").trim();
    if (!query || !sectionEditorEl) return;
    const text = sectionEditorEl.innerText || "";
    if (!text.toLowerCase().includes(query.toLowerCase())) {
      setStatus(`"${query}" not found in current section.`);
      return;
    }
    const walker = document.createTreeWalker(sectionEditorEl, NodeFilter.SHOW_TEXT);
    let node = walker.nextNode();
    while (node) {
      const index = String(node.nodeValue || "").toLowerCase().indexOf(query.toLowerCase());
      if (index >= 0) {
        const range = document.createRange();
        range.setStart(node, index);
        range.setEnd(node, index + query.length);
        const selection = window.getSelection();
        selection?.removeAllRanges();
        selection?.addRange(range);
        break;
      }
      node = walker.nextNode();
    }
  });

  // Edit is always-on for the selected section (no modal / Edit button).

  newSectionToolbarEl?.addEventListener("click", async (event) => {
    const button = event.target.closest("button");
    if (!button) return;
    const cmd = String(button.dataset.cmd || "").trim();
    const action = String(button.dataset.action || "").trim();
    if (cmd) {
      execEditorCommand(cmd);
      return;
    }
    if (action === "insertTable") {
      insertEditorHtml(
        '<table><tr><th>Column 1</th><th>Column 2</th></tr><tr><td contenteditable="true">Value</td><td contenteditable="true">Value</td></tr></table><p></p>'
      );
      return;
    }
    if (action === "insertChecklist") {
      insertEditorHtml("<ul><li>[ ] Checklist item</li></ul><p></p>");
      return;
    }
    if (action === "insertLink") {
      const url = window.prompt("Enter hyperlink URL", "https://");
      if (!url) return;
      execEditorCommand("createLink", url);
      return;
    }
    if (action === "insertEquation") {
      const eq = window.prompt("Equation", "E = mc^2");
      if (!eq) return;
      insertEditorHtml(`<p>Equation: ${escapeHtml(eq)}</p>`);
      return;
    }
    if (action === "insertCode") {
      insertEditorHtml("<pre><code>// code block</code></pre><p></p>");
      return;
    }
    if (action === "insertImage") {
      newSectionImageInput?.click();
    }
  });

  newSectionImageInput?.addEventListener("change", async () => {
    const files = Array.from(newSectionImageInput.files || []);
    for (const file of files) {
      try {
        await insertImageFileIntoEditor(file);
      } catch (error) {
        setStatus(error?.message || "Could not insert image.");
      }
    }
    newSectionImageInput.value = "";
  });

  newSectionEditorEl?.addEventListener("paste", async (event) => {
    const items = Array.from(event.clipboardData?.items || []);
    const imageItem = items.find((item) => String(item.type || "").startsWith("image/"));
    if (!imageItem) return;
    event.preventDefault();
    const file = imageItem.getAsFile();
    if (!file) return;
    try {
      await insertImageFileIntoEditor(file);
    } catch (error) {
      setStatus(error?.message || "Could not paste image.");
    }
  });

  newSectionEditorEl?.addEventListener("drop", async (event) => {
    const files = Array.from(event.dataTransfer?.files || []);
    const images = files.filter((file) => String(file.type || "").startsWith("image/"));
    if (!images.length) return;
    event.preventDefault();
    for (const file of images) {
      try {
        await insertImageFileIntoEditor(file);
      } catch (error) {
        setStatus(error?.message || "Could not drop image.");
      }
    }
  });

  newSectionCancelBtn?.addEventListener("click", () => {
    closeNewSectionDialog();
  });

  newSectionSaveBtn?.addEventListener("click", async () => {
    const action = String(pendingSectionInsertAction || "").trim();
    if (!action) {
      closeNewSectionDialog();
      return;
    }
    const heading = String(newSectionTitleEl?.value || "").trim();
    if (!heading) {
      setStatus("Section title is required.", true);
      newSectionTitleEl?.focus();
      return;
    }
    const contentBlocks = collectNewSectionBlocks();
    closeNewSectionDialog();
    await runDraftAction(action, {
      fromAuthoringDialog: true,
      heading,
      contentBlocks,
    });
  });

  function suggestionTexts(suggestion) {
    // Prefer stored rewrite engine fields — never regenerate in the popup.
    const storedBefore = String(
      suggestion?.original_text || suggestion?.display_before || ""
    ).trim();
    const storedAfter = String(
      suggestion?.rewritten_text || suggestion?.display_after || ""
    ).trim();
    if (storedBefore || storedAfter) {
      if (suggestion?.display_before || suggestion?.display_after) {
        return {
          before: String(suggestion.display_before || storedBefore).trim(),
          after: String(suggestion.display_after || storedAfter).trim(),
        };
      }
      return { before: storedBefore, after: storedAfter };
    }
    const embedded = suggestion?.optimization_result;
    if (embedded && typeof embedded === "object") {
      const before = String(embedded.original_text || "").trim();
      const after = String(embedded.optimized_text || "").trim();
      if (before || after) return { before, after };
    }
    return {
      before: String(suggestion?.old_text || suggestion?.before_text || "").trim(),
      after: String(suggestion?.optimized_text || suggestion?.new_text || suggestion?.after_text || "").trim(),
    };
  }

  const CHECKLIST_REVIEW_CATALOG = {
    verbosity_wordiness: {
      category: "Sentence Optimization",
      optimization_type: "Sentence Simplification",
      rule: "Remove redundant wording.",
      reason: "Repeated or filler wording detected; rewritten for clarity.",
    },
    over_explanation: {
      category: "Sentence Optimization",
      optimization_type: "Sentence Simplification",
      rule: "Remove over-explanation.",
      reason: "Unnecessary explanatory wording removed for improved clarity.",
    },
    low_information_density: {
      category: "Sentence Optimization",
      optimization_type: "Sentence Densification",
      rule: "Increase information density.",
      reason: "Low-value wording detected; condensed while preserving meaning.",
    },
    passive_voice_overuse: {
      category: "GxP Language",
      optimization_type: "Passive → Active Voice",
      rule: "Prefer active instructional voice.",
      reason: "Instruction rewritten from passive to active voice for clarity.",
    },
    semantic_redundancy: {
      category: "Content Consolidation",
      optimization_type: "Redundancy Removal",
      rule: "Merge semantically redundant statements.",
      reason: "Overlapping statements detected; consolidated into one clear instruction.",
    },
    repeated_definitions: {
      category: "Content Consolidation",
      optimization_type: "Definition Consolidation",
      rule: "Remove repeated definitions.",
      reason: "Repeated definition detected; retained a single authoritative statement.",
    },
    merge_content: {
      category: "Content Consolidation",
      optimization_type: "Paragraph Merge",
      rule: "Merge related procedural content.",
      reason: "Related steps were fragmented; merged for continuous procedure flow.",
    },
    section_level_duplication: {
      category: "Structure",
      optimization_type: "Section Deduplication",
      rule: "Remove duplicated section content.",
      reason: "Duplicated section content detected and consolidated.",
    },
    structural_misfit: {
      category: "Structure",
      optimization_type: "Structural Clarification",
      rule: "Convert misfit structure into clearer form.",
      reason: "Content structure did not match procedural intent; rewritten for fit.",
    },
    irrelevant_content: {
      category: "Relevance",
      optimization_type: "Irrelevant Content Removal",
      rule: "Remove content outside procedure scope.",
      reason: "Content appears unrelated to the procedure and is proposed for removal.",
    },
    flow_breaks: {
      category: "Flow",
      optimization_type: "Flow Repair",
      rule: "Repair broken procedural flow.",
      reason: "Broken narrative flow detected; rewritten for sequential clarity.",
    },
    formatting_inefficiency: {
      category: "Formatting",
      optimization_type: "Spacing Tightening",
      rule: "Reduce excess blank space / line spacing.",
      reason: "Excess spacing detected; tightened for denser document layout.",
    },
    table_padding: {
      category: "Formatting",
      optimization_type: "Table Padding Reduction",
      rule: "Tighten table cell padding.",
      reason: "Excess table padding detected; tightened for readability.",
    },
    image_detection: {
      category: "Images",
      optimization_type: "Image Optimization",
      rule: "Optimize blank or redundant image workspace.",
      reason: "Image workspace can be cropped or merged for a cleaner layout.",
    },
  };

  function catalogForIssueType(issueType) {
    const key = String(issueType || "").trim();
    if (CHECKLIST_REVIEW_CATALOG[key]) return CHECKLIST_REVIEW_CATALOG[key];
    const label = key.replaceAll("_", " ").replace(/\b\w/g, (ch) => ch.toUpperCase()) || "Document Optimization";
    return {
      category: label,
      optimization_type: label,
      rule: `Apply ${label.toLowerCase()} checklist rule.`,
      reason: `Checklist rule triggered for ${label.toLowerCase()}.`,
    };
  }

  function splitReviewSentences(text) {
    const value = String(text || "").replace(/\s+/g, " ").trim();
    if (!value) return [];
    return value.split(/(?<=[.!?])\s+(?=[A-Z0-9"'])/).map((part) => part.trim()).filter(Boolean);
  }

  function buildClientWordDiff(before, after) {
    const tokenize = (value) => String(value || "").split(/(\s+|[^\w\s]+)/).filter((token) => token !== "");
    const a = tokenize(before);
    const b = tokenize(after);
    // Simple LCS-ish diff via dynamic programming for short SOP sentences.
    const m = a.length;
    const n = b.length;
    const dp = Array.from({ length: m + 1 }, () => Array(n + 1).fill(0));
    for (let i = m - 1; i >= 0; i -= 1) {
      for (let j = n - 1; j >= 0; j -= 1) {
        dp[i][j] = a[i] === b[j] ? dp[i + 1][j + 1] + 1 : Math.max(dp[i + 1][j], dp[i][j + 1]);
      }
    }
    const tokens = [];
    let i = 0;
    let j = 0;
    while (i < m && j < n) {
      if (a[i] === b[j]) {
        tokens.push({ op: "equal", text: a[i] });
        i += 1;
        j += 1;
      } else if (dp[i + 1][j] >= dp[i][j + 1]) {
        tokens.push({ op: "delete", text: a[i] });
        i += 1;
      } else {
        tokens.push({ op: "insert", text: b[j] });
        j += 1;
      }
    }
    while (i < m) {
      tokens.push({ op: "delete", text: a[i] });
      i += 1;
    }
    while (j < n) {
      tokens.push({ op: "insert", text: b[j] });
      j += 1;
    }
    return tokens;
  }

  function resolveSuggestionReview(suggestion) {
    const issueType = String(suggestion?.issue_type || "").trim();
    const catalog = catalogForIssueType(issueType);
    const checklistItem = (session?.selected_checklist_items || []).find(
      (item) => String(item.id || item.issue_id || "") === String(suggestion?.issue_id || "")
    );
    const { before, after } = suggestionTexts(suggestion);
    let displayBefore = String(suggestion?.display_before || before).trim();
    let displayAfter = String(suggestion?.display_after || after).trim();
    if (!suggestion?.display_before && !suggestion?.display_after) {
      const beforeSentences = splitReviewSentences(before);
      const afterSentences = splitReviewSentences(after);
      if (beforeSentences.length > 1 || afterSentences.length > 1) {
        const beforeSet = new Set(beforeSentences.map((item) => item.toLowerCase()));
        const afterSet = new Set(afterSentences.map((item) => item.toLowerCase()));
        const changedBefore = beforeSentences.filter((item) => !afterSet.has(item.toLowerCase()));
        const changedAfter = afterSentences.filter((item) => !beforeSet.has(item.toLowerCase()));
        if (changedBefore.length || changedAfter.length) {
          displayBefore = changedBefore.join(" ") || before;
          displayAfter = changedAfter.join(" ") || after;
        }
      }
    }
    if (String(suggestion?.action || "") === "delete_paragraph" && !displayAfter) {
      displayAfter = "(Content proposed for removal)";
    }
        const location = suggestion?.location || {};
    const category =
      suggestion?.checklist_category ||
      checklistItem?.category_title ||
      checklistItem?.title ||
      catalog.category;
    const rule =
      suggestion?.checklist_rule ||
      checklistItem?.recommended_action ||
      catalog.rule;
    const optimizationType = suggestion?.optimization_type || suggestion?.action_label || catalog.optimization_type;
    const reason =
      suggestion?.rewrite_reason || suggestion?.reason || checklistItem?.reason || catalog.reason;
    const diffTokens =
      Array.isArray(suggestion?.diff_tokens) && suggestion.diff_tokens.length
        ? suggestion.diff_tokens
        : buildClientWordDiff(displayBefore, displayAfter);
    return {
      optimizationType,
      category,
      rule,
      triggeredChecklist: suggestion?.triggered_checklist || `${category} → ${rule}`,
      reason,
      location: {
        section: location.section || suggestion?.section_title || "",
        subsection: location.subsection || "",
        page: Number(location.page || 0) || pageForParagraph(suggestion?.target_paragraph_id) || 0,
        paragraph: Number(location.paragraph || location.paragraph_number || 0) || 0,
        paragraph_id: location.paragraph_id || suggestion?.target_paragraph_id || "",
      },
      displayBefore,
      displayAfter,
      matchedSentence: suggestion?.matched_sentence || splitReviewSentences(displayBefore)[0] || "",
      diffTokens,
      confidence: Math.round((suggestion?.confidence ?? suggestion?.confidence_score ?? 0) * 100),
    };
  }

  function renderDiffHtml(tokens) {
    return (tokens || [])
      .map((token) => {
        const text = escapeHtml(token.text || "");
        if (!text) return "";
        if (token.op === "insert") return `<span class="diff-insert">${text}</span>`;
        if (token.op === "delete") return `<span class="diff-delete">${text}</span>`;
        return `<span class="diff-equal">${text}</span>`;
      })
      .join("");
  }

  function renderSessionDiagnostics(payload) {
    const body = document.getElementById("diagnosticsBody");
    if (!body) return;
    const summary = payload?.rewrite_summary || payload?.summary?.rewrite_summary || {};
    const failed = Array.isArray(payload?.failed_suggestions)
      ? payload.failed_suggestions
      : Array.isArray(payload?.summary?.failed_suggestions)
        ? payload.summary.failed_suggestions
        : [];
    const validatedCount =
      summary.validated_suggestions ??
      payload?.validated_count ??
      (session?.llm_suggestions || []).length ??
      0;
    const rejectedCount = summary.rejected_suggestions ?? payload?.rejected_suggestions_count ?? failed.length;
    const reasons = Array.isArray(summary.reasons)
      ? summary.reasons
      : (payload?.failure_reasons || []).map((row) => row.reason || row).filter(Boolean);
    const reasonHtml = reasons.length
      ? `<ul class="diag-reason-list">${reasons
          .map((reason) => `<li>${escapeHtml(String(reason))}</li>`)
          .join("")}</ul>`
      : `<p class="dialog-meta">No rejected rewrites in this session.</p>`;
    const failedCards = failed
      .map((item) => {
        const sid = escapeHtml(String(item.suggestion_id || "—"));
        return `<details class="diag-failed-item">
          <summary>${sid} · ${escapeHtml(String(item.category || item.issue_type || "rewrite"))}</summary>
          <div class="diagnostics-grid diag-failed-grid">
            <div class="diag-item"><span class="diag-label">Suggestion ID</span>${sid}</div>
            <div class="diag-item"><span class="diag-label">Category</span>${escapeHtml(
              String(item.category || item.issue_type || "—")
            )}</div>
            <div class="diag-item"><span class="diag-label">Failed Stage</span>${escapeHtml(
              String(item.failed_stage || "—")
            )}</div>
            <div class="diag-item"><span class="diag-label">Semantic Score</span>${escapeHtml(
              String(item.semantic_score ?? "—")
            )}</div>
            <div class="diag-item"><span class="diag-label">Reviewer Score</span>${escapeHtml(
              String(item.reviewer_score ?? "—")
            )}</div>
            <div class="diag-item"><span class="diag-label">Retry Count</span>${escapeHtml(
              String(item.retry_count ?? 0)
            )}</div>
            <div class="diag-item"><span class="diag-label">Failure Reason</span>${escapeHtml(
              String(item.failure_reason || "—")
            )}</div>
          </div>
        </details>`;
      })
      .join("");
    body.innerHTML = `
      <div class="diag-summary-block">
        <h4>Rewrite Summary</h4>
        <div class="diagnostics-grid">
          <div class="diag-item"><span class="diag-label">Validated Suggestions</span>${escapeHtml(
            String(validatedCount)
          )}</div>
          <div class="diag-item"><span class="diag-label">Rejected Suggestions</span>${escapeHtml(
            String(rejectedCount)
          )}</div>
        </div>
        <p class="diag-label" style="margin-top:0.75rem">Reasons</p>
        ${reasonHtml}
      </div>
      ${failed.length ? `<div class="diag-failed-list"><h4>Failed rewrites</h4>${failedCards}</div>` : ""}
    `;
  }

  async function refreshDeveloperDiagnostics() {
    if (!sessionId) return;
    try {
      const payload = await fetchJson(`/rewrite/diagnostics/${sessionId}`);
      renderSessionDiagnostics(payload);
    } catch (error) {
      const body = document.getElementById("diagnosticsBody");
      if (body) {
        body.innerHTML = `<p class="dialog-meta">${escapeHtml(
          error.message || "Diagnostics unavailable."
        )}</p>`;
      }
    }
  }

  function updateLlmBlockedBanner() {
    const banner = document.getElementById("llmBlockedBanner");
    if (!banner) return;
    const mode = String(session?.meta?.llm_mode || "");
    const err = String(session?.meta?.suggestions_error || "");
    if (mode === "blocked" || /LLM Configuration Failed/i.test(err)) {
      banner.hidden = false;
      banner.textContent =
        err ||
        "LLM is blocked or misconfigured. Rewrite generation is disabled until credentials/connectivity are fixed.";
      return;
    }
    banner.hidden = true;
    banner.textContent = "";
  }

  function renderTextSuggestionPreview(suggestion) {
    const review = resolveSuggestionReview(suggestion);
    const locationLines = [
      review.location.section ? escapeHtml(review.location.section) : "",
      review.location.subsection ? escapeHtml(review.location.subsection) : "",
      review.location.page ? `Page ${review.location.page}` : "",
      review.location.paragraph ? `Paragraph ${review.location.paragraph}` : "",
    ].filter(Boolean);
    const beforeNorm = review.displayBefore.replace(/\s+/g, " ").trim().toLowerCase();
    const afterNorm = review.displayAfter.replace(/\s+/g, " ").trim().toLowerCase();
    const isMergeSuggestion =
      String(suggestion?.action || "") === "merge_paragraphs" ||
      String(suggestion?.apply_mode || "") === "merge" ||
      (Array.isArray(suggestion?.merge_paragraph_ids) && suggestion.merge_paragraph_ids.length > 1);
    const structuralMergeChange =
      isMergeSuggestion &&
      (review.displayBefore.includes("\n") ||
        (suggestion?.merge_paragraph_ids || []).length > 1 ||
        beforeNorm !== afterNorm);
    const noRealChange = beforeNorm && beforeNorm === afterNorm && !structuralMergeChange;
    const badges = [suggestion?.fallback ? `<span class="fallback-badge">Fallback</span>` : ""].join("");
    dialogTitle.textContent = review.optimizationType || "Review Suggestion";
    dialogAction.innerHTML = `${escapeHtml(review.triggeredChecklist)}${badges}`;
    if (dialogReason) {
      dialogReason.hidden = true;
      dialogReason.textContent = "";
    }
    const acceptBtn = document.getElementById("acceptSuggestionBtn");
    if (acceptBtn) acceptBtn.disabled = false;
    dialogPreview.innerHTML = `
      <dl class="review-meta-grid">
        <dt>Optimization Type</dt>
        <dd>${escapeHtml(review.optimizationType)}</dd>
        <dt>Reason</dt>
        <dd>${escapeHtml(review.reason)}</dd>
        <dt>Triggered Checklist</dt>
        <dd>${escapeHtml(review.triggeredChecklist)}</dd>
        <dt>Location</dt>
        <dd>${locationLines.join("<br>") || "Document location unavailable"}</dd>
        ${
          review.matchedSentence
            ? `<dt>Matched Sentence</dt><dd>${escapeHtml(review.matchedSentence)}</dd>`
            : ""
        }
      </dl>
      ${
        noRealChange
          ? `<div class="review-block" style="border-color:#f59e0b;background:#fffbeb"><p>This suggestion has no meaningful text change yet. Reject it or start a new rewrite session to regenerate.</p></div>`
          : ""
      }
      <section class="review-block">
        <h4>Before</h4>
        <p class="review-text-preserve">${escapeHtml(review.displayBefore) || "<em>Empty</em>"}</p>
      </section>
      <section class="review-block">
        <h4>After</h4>
        <p class="review-text-preserve">${escapeHtml(review.displayAfter) || "<em>Empty</em>"}</p>
      </section>
      <section class="review-block">
        <h4>Visual Diff</h4>
        <div class="review-diff">${
          noRealChange
            ? "<em>No textual differences.</em>"
            : isMergeSuggestion && structuralMergeChange
              ? `<div class="merge-change-note">Merges numbered list items into one paragraph.</div>${
                  renderDiffHtml(review.diffTokens) || escapeHtml(review.displayAfter)
                }`
              : renderDiffHtml(review.diffTokens) || escapeHtml(review.displayAfter)
        }</div>
      </section>
      <div class="review-confidence">Confidence ${review.confidence}%</div>
    `;
  }

  function openSuggestion(suggestion) {
    if (!suggestion) return;
    if (!suggestionIsReviewable(suggestion) && String(suggestion.status || "").toLowerCase() !== "accepted") {
      setStatus("Only validated rewrites can be reviewed. Wait for generation to finish.", true);
      return;
    }
    activeSuggestion = suggestion;
    highlightOriginalTargets(paragraphIdsForSuggestion(suggestion), { scroll: true });
    if (isImageSuggestion(suggestion)) {
      const review = resolveSuggestionReview(suggestion);
      dialogTitle.textContent = review.optimizationType || "Image Optimization";
      dialogAction.textContent = review.triggeredChecklist;
      if (dialogReason) {
        dialogReason.hidden = true;
      }
      renderImageSuggestionPreview(suggestion);
      dialog.showModal();
      return;
    }
    renderTextSuggestionPreview(suggestion);
    dialog.showModal();
  }

  function buildPendingQueue(sectionId, action) {
    // Prefer paragraph-scoped pending items, then fall back to the whole section.
    const scoped = sectionSuggestions(sectionId, activeParagraphIds).filter(
      (item) => item.action === action && suggestionIsReviewable(item)
    );
    pendingSuggestions = scoped.length
      ? scoped
      : sectionSuggestions(sectionId, null, { preferParagraphScope: false }).filter(
          (item) => item.action === action && suggestionIsReviewable(item)
        );
    currentSuggestionIndex = 0;
    return pendingSuggestions;
  }

  function nextPendingSuggestion(sectionId, action, afterSuggestionId) {
    const items = sectionSuggestions(sectionId, null, { preferParagraphScope: false }).filter(
      (item) => item.action === action && suggestionIsReviewable(item)
    );
    if (!items.length) return null;
    if (!afterSuggestionId) return items[0];
    const idx = items.findIndex((item) => item.suggestion_id === afterSuggestionId);
    return items[idx + 1] || null;
  }

  function anyPendingSuggestions() {
    return validatedSuggestions().some((item) => suggestionIsReviewable(item));
  }

  async function openNextSuggestion(sectionId, action) {
    if (suggestionsAreGenerating() || decisionInFlight) {
      setStatus("Edit options are still preparing. Please wait…");
      return;
    }
    buildPendingQueue(sectionId, action);
    if (pendingSuggestions.length) {
      openSuggestion(pendingSuggestions[0]);
      return;
    }

    if (!suggestionsNeedGeneration() && session?.suggestions_generated) {
      setStatus("No validated rewrite is available for this checklist action. Try another section.", true);
      renderActionToolbar(sectionId, activeParagraphIds);
      return;
    }

    setStatus("Preparing edit options for this checklist action…");
    actionToolbarEl.innerHTML = `<button class="action-btn action-btn--loading" type="button" disabled>Loading edit options…</button>`;

    const force = Boolean(session?.suggestions_generated && validatedSuggestions().length);
    try {
      await fetchJson(`/rewrite/session/${sessionId}/generate${force ? "?force=1" : ""}`, {
        method: "POST",
      });
      await refreshSessionSuggestions();
      buildPendingQueue(sectionId, action);
      if (pendingSuggestions.length) {
        openSuggestion(pendingSuggestions[0]);
        return;
      }
      setStatus("No validated rewrite is available for this action yet. Try another section.", true);
      renderActionToolbar(sectionId, activeParagraphIds);
    } catch (error) {
      setStatus(error.message || "Could not load edit options.", true);
      renderActionToolbar(sectionId, activeParagraphIds);
    }
  }

  function formatEnhanceCompareText(value, { limit = 4000 } = {}) {
    const text = String(value || "").replace(/\r\n/g, "\n").trim();
    if (!text) return "(empty)";
    if (text.length <= limit) return text;
    return `${text.slice(0, limit).trimEnd()}\n\n…`;
  }

  function renderActionToolbar(sectionId, paragraphIds = null) {
    if (!sectionId) {
      actionToolbarEl.innerHTML = "";
      return;
    }
    const sid = String(sectionId || "");
    const enhancing = sectionAnalysisInFlightId === sid;
    const savedPrompt = String(aiEnhancePromptBySection[sid] || "");
    const pending = pendingEnhanceBySection[sid];
    if (actionToolbarEl) {
      actionToolbarEl.classList.toggle("has-pending-enhance", Boolean(pending));
    }

    const suggestionHtml = pending
      ? `<div class="ai-suggestion-cards">
          <div class="ai-suggestion-card">
            <div class="ai-suggestion-card-head">
              <h4>Review AI suggestion</h4>
              <span class="ai-suggestion-badge">Pending</span>
            </div>
            <p class="ai-suggestion-explanation">${escapeHtml(
              String(pending.user_instruction || "Suggested rewrite")
            )}</p>
            <div class="ai-suggestion-scroll">
              <div class="ai-before-after" role="group" aria-label="Before and after comparison">
                <div class="ai-ba-panel ai-ba-panel--before">
                  <div class="ai-ba-label">Before</div>
                  <pre class="ai-ba-text">${escapeHtml(
                    formatEnhanceCompareText(pending.before_text)
                  )}</pre>
                </div>
                <div class="ai-ba-panel ai-ba-panel--after">
                  <div class="ai-ba-label">After</div>
                  <pre class="ai-ba-text">${escapeHtml(
                    formatEnhanceCompareText(pending.after_text)
                  )}</pre>
                </div>
              </div>
            </div>
            <div class="ai-suggestion-card-actions">
              <button class="action-btn action-btn--ghost" type="button" id="aiEnhanceCancel">Cancel</button>
              <button class="action-btn action-btn--apply" type="button" id="aiEnhanceApply">Apply</button>
            </div>
          </div>
        </div>`
      : "";

    actionToolbarEl.innerHTML = `
      <div class="ai-enhance-compose${pending ? " is-reviewing" : ""}">
        <div class="ai-enhance-compose-title">Enhance with AI</div>
        <textarea
          id="aiEnhancePrompt"
          class="ai-enhance-prompt"
          rows="2"
          maxlength="2000"
          placeholder="Any rewrite request works — e.g. summarize, make bullet points, merge paragraphs, add a table…"
          ${enhancing || pending ? "disabled" : ""}
        ></textarea>
        <button class="ai-enhance-submit" type="button" id="aiEnhanceSubmit"${enhancing || pending ? " disabled" : ""}>
          <span class="ai-enhance-sparkles" aria-hidden="true">✦</span>
          ${enhancing ? "Enhancing…" : "Enhance section"}
        </button>
        ${suggestionHtml}
      </div>
    `;

    const promptEl = document.getElementById("aiEnhancePrompt");
    if (promptEl) promptEl.value = savedPrompt;
    const submitBtn = document.getElementById("aiEnhanceSubmit");
    promptEl?.addEventListener("input", () => {
      aiEnhancePromptBySection[sid] = String(promptEl.value || "");
    });
    submitBtn?.addEventListener("click", async () => {
      const instruction = String(promptEl?.value || "").trim();
      if (!instruction) {
        setStatus("Describe how this section should be improved before enhancing.", true);
        promptEl?.focus();
        return;
      }
      aiEnhancePromptBySection[sid] = instruction;
      setStatus("Enhancing section from your description…");
      try {
        await enhanceSelectedSection(sectionId, { userInstruction: instruction });
      } catch (error) {
        setStatus(error?.message || "Section enhancement failed.", true);
      }
    });
    document.getElementById("aiEnhanceApply")?.addEventListener("click", async () => {
      try {
        await applyPendingEnhance(sid);
      } catch (error) {
        setStatus(error?.message || "Could not apply AI suggestion.", true);
      }
    });
    document.getElementById("aiEnhanceCancel")?.addEventListener("click", async () => {
      try {
        await cancelPendingEnhance(sid);
      } catch (error) {
        setStatus(error?.message || "Could not cancel AI suggestion.", true);
      }
    });
  }

  function stopSuggestionsPolling() {
    if (suggestionsPollTimer) {
      window.clearTimeout(suggestionsPollTimer);
      suggestionsPollTimer = null;
    }
  }

  async function refreshSessionSuggestions() {
    const refreshed = await fetchJson(`/rewrite/session/${sessionId}`);
    session = refreshed;
    if (!originalBlocks.length) {
      originalBlocks = refreshed.original_blocks || originalBlocks;
    }
    renderSections();
    if (activeSectionId) {
      renderSectionEditor(activeSectionId);
      renderActionToolbar(activeSectionId, activeParagraphIds);
    }
    refreshDeveloperDiagnostics();
    return refreshed;
  }

  async function ensureSuggestionsReady() {
    if (session?.suggestions_generated && !suggestionsNeedGeneration()) {
      if (activeSectionId) renderActionToolbar(activeSectionId, activeParagraphIds);
      const err = session?.meta?.suggestions_error;
      if (err && !validatedSuggestions().length) {
        setStatus(`Edit options finished with errors: ${err}`, true);
      }
      return;
    }
    if (activeSectionId) renderActionToolbar(activeSectionId, activeParagraphIds);

    if (!session?.meta?.suggestions_generating) {
      try {
        await fetchJson(`/rewrite/session/${sessionId}/generate`, { method: "POST" });
        await refreshSessionSuggestions();
        if (session?.suggestions_generated) {
          const err = session?.meta?.suggestions_error;
          const count = session.llm_suggestions?.length || 0;
          const mode = session?.meta?.llm_mode === "llm" ? "LLM" : "fallback";
          if (err) {
            setStatus(`Edit options finished with errors: ${err}`, true);
          } else {
            setStatus(
              `Rewrite workspace ready (${previewMode}). ${count} suggestion${count === 1 ? "" : "s"} loaded via ${mode}.`
            );
          }
          return;
        }
      } catch (error) {
        console.warn("[rewrite-workspace] suggestion generate request failed:", error);
        await refreshSessionSuggestions().catch(() => null);
        if (session?.suggestions_generated) {
          const err = session?.meta?.suggestions_error || error.message;
          setStatus(
            err
              ? `Edit options finished with errors: ${err}`
              : `Rewrite workspace ready (${previewMode}). ${session.llm_suggestions?.length || 0} suggestions loaded.`,
            Boolean(session?.meta?.suggestions_error)
          );
          if (activeSectionId) renderActionToolbar(activeSectionId, activeParagraphIds);
          return;
        }
      }
    }

    stopSuggestionsPolling();
    let generateRetried = false;
    const poll = async (attempt = 0) => {
      // Keep polling while backend reports generation in progress (LLM can take several minutes).
      const maxAttempts = 300; // ~6 minutes at 1.2s
      if (attempt >= maxAttempts) {
        setStatus("Edit options are taking longer than expected. Try refreshing the page.", true);
        if (activeSectionId) renderActionToolbar(activeSectionId, activeParagraphIds);
        return;
      }
      try {
        await refreshSessionSuggestions();
        if (session?.suggestions_generated) {
          const err = session?.meta?.suggestions_error;
          const count = session.llm_suggestions?.length || 0;
          const mode = session?.meta?.llm_mode === "llm" ? "LLM" : "fallback";
          if (err) {
            setStatus(`Edit options finished with errors: ${err}`, true);
          } else {
            setStatus(
              `Rewrite workspace ready (${previewMode}). ${count} suggestion${count === 1 ? "" : "s"} loaded via ${mode}.`
            );
          }
          if (activeSectionId) renderActionToolbar(activeSectionId, activeParagraphIds);
          return;
        }
        if (
          !session?.meta?.suggestions_generating &&
          !session?.suggestions_generated &&
          !generateRetried
        ) {
          generateRetried = true;
          try {
            await fetchJson(`/rewrite/session/${sessionId}/generate`, { method: "POST" });
            await refreshSessionSuggestions();
            if (session?.suggestions_generated) {
              const mode = session?.meta?.llm_mode === "llm" ? "LLM" : "fallback";
              setStatus(
                `Rewrite workspace ready (${previewMode}). ${session.llm_suggestions?.length || 0} suggestions loaded via ${mode}.`
              );
              if (activeSectionId) renderActionToolbar(activeSectionId, activeParagraphIds);
              return;
            }
          } catch (error) {
            console.warn("[rewrite-workspace] suggestion generate retry failed:", error);
          }
        }
        const progress = session?.meta?.suggestions_progress;
        const done = Number(progress?.done || 0);
        const total = Number(progress?.total || 0);
        if (total > 0) {
          setStatus(`Generating edit options… ${done}/${total}`);
        } else {
          setStatus("Generating edit options from checklist items…");
        }
        if (attempt === 0 || attempt % 4 === 0) {
          const done = Number(progress?.done || 0);
          const total = Number(progress?.total || 0);
          const elapsed = Math.round(attempt * 1.2);
          if (total > 0) {
            setStatus(`Loading edit options… ${done}/${total} (${elapsed}s)`);
          } else {
            setStatus(`Loading edit options… (${elapsed}s)`);
          }
        }
      } catch (error) {
        console.warn("[rewrite-workspace] suggestion poll failed:", error);
      }
      suggestionsPollTimer = window.setTimeout(() => poll(attempt + 1), 1200);
    };
    poll(0);
  }

  function assetUrlFromPath(pathOrFilename) {
    const raw = String(pathOrFilename || "").trim();
    if (!raw) return "";
    if (raw.startsWith("/optimizer/") || raw.startsWith("/api/optimizer/")) return raw;
    const filename = raw.split("\\").pop().split("/").pop();
    return filename ? optimizerApiPath(`/rewrite/session/${sessionId}/assets/${encodeURIComponent(filename)}`) : "";
  }

  function isImageSuggestion(suggestion) {
    return (
      String(suggestion?.category || "").toLowerCase() === "image" ||
      String(suggestion?.issue_type || "") === "image_detection" ||
      ["crop_image", "merge_images_side_by_side", "optimize_image"].includes(String(suggestion?.action || ""))
    );
  }

  function renderImageSuggestionPreview(suggestion) {
    const review = resolveSuggestionReview(suggestion);
    const originals = Array.isArray(suggestion.evidence_images) && suggestion.evidence_images.length
      ? suggestion.evidence_images
      : [{ path: suggestion.original_image, caption: "Original" }];
    const optimized = Array.isArray(suggestion.solution_images) && suggestion.solution_images.length
      ? suggestion.solution_images
      : [{ path: suggestion.optimized_image, caption: "Optimized" }];
    const kind = suggestion.image_issue_kind || "";
    const confidence = review.confidence;
    const locationLines = [
      review.location.section ? escapeHtml(review.location.section) : "",
      review.location.subsection ? escapeHtml(review.location.subsection) : "",
      review.location.page ? `Page ${review.location.page}` : "",
      review.location.paragraph ? `Paragraph ${review.location.paragraph}` : "",
    ].filter(Boolean);
    dialogPreview.innerHTML = `
      <dl class="review-meta-grid">
        <dt>Optimization Type</dt>
        <dd>${escapeHtml(review.optimizationType)}</dd>
        <dt>Reason</dt>
        <dd>${escapeHtml(review.reason)}</dd>
        <dt>Triggered Checklist</dt>
        <dd>${escapeHtml(review.triggeredChecklist)}</dd>
        <dt>Location</dt>
        <dd>${locationLines.join("<br>") || "Document location unavailable"}</dd>
      </dl>
      <div class="image-compare">
        <div class="image-compare-column">
          <div class="image-compare-label">Original</div>
          <div class="image-compare-grid ${kind === "side_by_side" ? "image-compare-grid--stack" : ""}">
            ${originals
              .map(
                (image, index) => `
              <figure class="image-compare-item">
                ${lazyImageMarkup(assetUrlFromPath(image.url || image.path || image.filename), {
                  alt: image.caption || `Original ${index + 1}`,
                  className: "doc-image",
                  eager: true,
                })}
                <figcaption>${escapeHtml(image.caption || `Original ${index + 1}`)}</figcaption>
              </figure>`
              )
              .join("")}
          </div>
        </div>
        <div class="image-compare-column">
          <div class="image-compare-label">Optimized (${kind === "side_by_side" ? "side by side" : "cropped"})</div>
          <div class="image-compare-grid">
            ${optimized
              .map(
                (image, index) => `
              <figure class="image-compare-item">
                ${lazyImageMarkup(assetUrlFromPath(image.url || image.path || image.filename || suggestion.optimized_image), {
                  alt: image.caption || `Optimized ${index + 1}`,
                  className: "doc-image",
                  eager: true,
                })}
                <figcaption>${escapeHtml(image.caption || `Optimized ${index + 1}`)}</figcaption>
              </figure>`
              )
              .join("")}
          </div>
        </div>
      </div>
      <div class="review-confidence">Confidence ${confidence}%</div>
    `;
    activateLazyImages(dialogPreview);
  }

  async function submitDecision(decision) {
    if (!activeSuggestion || decisionInFlight) return;
    const suggestionId = String(activeSuggestion.suggestion_id || "").trim();
    if (!suggestionId) {
      setStatus("This rewrite card is incomplete. Close it and open a validated suggestion.", true);
      return;
    }
    decisionInFlight = true;
    try {
      await refreshSessionSuggestions().catch(() => null);
      const live =
        validatedSuggestions().find((item) => String(item.suggestion_id) === suggestionId) || null;
      if (!live) {
        setStatus(
          "That rewrite is no longer available. Wait for generation to finish, then open a validated suggestion.",
          true
        );
        activeSuggestion = null;
        if (activeSectionId) renderActionToolbar(activeSectionId, activeParagraphIds);
        return;
      }
      if (decision === "accept" && !suggestionIsReviewable(live)) {
        setStatus("This rewrite is not ready to accept. Choose another validated suggestion.", true);
        activeSuggestion = null;
        return;
      }
      const suggestion = live;
      activeSuggestion = suggestion;
      setStatus(decision === "accept" ? "Applying changes…" : "Recording rejection…");
      const payload = await fetchJson(`/rewrite/session/${sessionId}/decision`, {
        method: "POST",
        body: JSON.stringify({
          suggestion_id: suggestion.suggestion_id,
          decision,
        }),
      });
      if (Array.isArray(payload.llm_suggestions)) {
        session.llm_suggestions = payload.llm_suggestions;
        session.validated_suggestions = payload.llm_suggestions;
      }
      if (Array.isArray(payload.accepted_changes)) {
        session.accepted_changes = payload.accepted_changes;
      }
      if (Array.isArray(payload.rejected_changes)) {
        session.rejected_changes = payload.rejected_changes;
      }
      if (!Array.isArray(payload.accepted_changes) || !Array.isArray(payload.rejected_changes)) {
        applySessionDecision(suggestion, decision);
      }
      previewBlocks = payload.preview_blocks || previewBlocks;
      previewPdfUrl = payload.preview_pdf_url || previewPdfUrl;
      previewPdfReady = Boolean(payload.preview_pdf_ready);
      activeSuggestion = null;
      renderSections();
      renderActionToolbar(activeSectionId, activeParagraphIds);

      if (decision === "accept") {
        const highlightIds = payload.changed_paragraph_ids || [];
        highlightOriginalTargets(highlightIds.length ? highlightIds : activeParagraphIds, {
          scroll: true,
        });
        if (payload.accept_perf_ms) {
          console.info("[rewrite-workspace] accept_perf_ms", payload.accept_perf_ms);
        }
        if (payload.preview_document?.paragraphs) {
          session.preview_document = payload.preview_document;
        }
        // Reload Word canvas from updated DOCX so accepted text stays format-faithful.
        invalidateWordDocumentEditor();
        if (activeSectionId) {
          await renderSectionWorkspace(activeSectionId);
        }
        markPreviewStale("Suggestion accepted. Click Generate to rebuild Preview.");
        setStatus("Suggestion accepted. Click Generate to update Preview, then Download.");
      } else {
        setStatus("Suggestion rejected. Preview unchanged.");
      }

      const sectionId = suggestion.section_id;
      const action = suggestion.action;
      const next = nextPendingSuggestion(sectionId, action, suggestion.suggestion_id);
      if (next) {
        window.setTimeout(() => openSuggestion(next), 0);
        return;
      }

      if (!anyPendingSuggestions()) {
        setStatus("All suggestions reviewed. Click Generate, then Download.");
        return;
      }

      setStatus("No more pending suggestions for this action. Select another action to continue.");
    } finally {
      decisionInFlight = false;
    }
  }

  dialog.addEventListener("close", () => {
    const value = dialog.returnValue;
    if (value === "accept" || value === "reject") {
      submitDecision(value).catch((error) => setStatus(error.message || "Could not record decision.", true));
    }
  });

  window.addEventListener("keydown", (event) => {
    const zKey = String(event.key || "").toLowerCase() === "z";
    if (!(event.ctrlKey || event.metaKey) || !zKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    runDraftAction("undo").catch((error) => {
      setStatus(error.message || "Could not undo section edit.", true);
    });
  });

  document.getElementById("backToOptimizerBtn").addEventListener("click", () => {
    const theme = params.get("theme") || "light";
    const embedded = embeddedMode ? "&embedded=1" : "";
    window.location.href = `${OPTIMIZER_API_BASE}/static/index.html?theme=${encodeURIComponent(theme)}${embedded}`;
  });

  const PANEL_IDS = ["outline", "editor", "preview"];
  const panelCollapseState = {
    outline: false,
    editor: false,
    preview: false,
  };

  function applyPanelCollapseState() {
    const grid = document.getElementById("rewriteGrid");
    if (!grid) return;
    for (const id of PANEL_IDS) {
      const panel = document.querySelector(`[data-panel="${id}"]`);
      const collapsed = Boolean(panelCollapseState[id]);
      panel?.classList.toggle("is-collapsed", collapsed);
      grid.classList.toggle(`is-collapsed-${id}`, collapsed);
      const btn = document.querySelector(`[data-panel-toggle="${id}"]`);
      if (btn) {
        const openLabel =
          id === "outline" ? "outline" : id === "editor" ? "editor" : "preview";
        btn.title = collapsed ? `Expand ${openLabel}` : `Collapse ${openLabel}`;
        btn.setAttribute(
          "aria-label",
          collapsed ? `Expand ${openLabel} panel` : `Collapse ${openLabel} panel`
        );
        btn.setAttribute("aria-expanded", collapsed ? "false" : "true");
      }
    }
  }

  function toggleWorkspacePanel(panelId) {
    const id = String(panelId || "");
    if (!PANEL_IDS.includes(id)) return;
    const next = !panelCollapseState[id];
    if (next) {
      const openCount = PANEL_IDS.filter((item) => !panelCollapseState[item]).length;
      if (openCount <= 1) {
        setStatus("Keep at least one panel open.", true);
        return;
      }
    }
    panelCollapseState[id] = next;
    applyPanelCollapseState();
  }

  document.querySelectorAll("[data-panel-toggle]").forEach((btn) => {
    btn.addEventListener("click", (event) => {
      event.preventDefault();
      event.stopPropagation();
      toggleWorkspacePanel(btn.getAttribute("data-panel-toggle") || "");
    });
  });
  applyPanelCollapseState();

  // Collapsed rail click expands that panel.
  document.querySelectorAll("[data-panel]").forEach((panel) => {
    panel.addEventListener("click", (event) => {
      if (!panel.classList.contains("is-collapsed")) return;
      if (event.target.closest("[data-panel-toggle]")) return;
      const id = panel.getAttribute("data-panel") || "";
      if (panelCollapseState[id]) toggleWorkspacePanel(id);
    });
  });

  async function downloadReviewDocx() {
    if (!finalPreviewReady || previewStale) {
      throw new Error("Click Generate first so Download matches the Preview.");
    }
    const docxUrl =
      previewDocxUrl ||
      optimizerApiPath(`/rewrite/session/${sessionId}/preview/docx?generated_only=1`);
    const withFlag = docxUrl.includes("generated_only=")
      ? docxUrl
      : `${docxUrl}${docxUrl.includes("?") ? "&" : "?"}generated_only=1`;
    const fallback = `rewrite-preview-${session?.run_id || sessionId}.docx`;
    return downloadOptimizerFile(withFlag, fallback, { logLabel: "preview-docx" });
  }

  async function ensurePreviewPdfReady({ attempts = 12, delayMs = 1500 } = {}) {
    const base =
      previewPdfUrl ||
      optimizerApiPath(`/rewrite/session/${sessionId}/preview/pdf`);
    // Kick conversion if needed.
    await fetch(optimizerAssetPath(`${base}${base.includes("?") ? "&" : "?"}regenerate=1`), {
      method: "GET",
      credentials: "same-origin",
    }).catch(() => null);

    for (let i = 0; i < attempts; i += 1) {
      const probeUrl = optimizerAssetPath(
        `${base}${base.includes("?") ? "&" : "?"}download_ts=${Date.now()}`
      );
      const response = await fetch(probeUrl, { method: "GET", credentials: "same-origin" });
      const contentType = String(response.headers.get("content-type") || "").toLowerCase();
      if (response.ok && contentType.includes("pdf")) {
        previewPdfReady = true;
        return base;
      }
      if (response.status === 202 || response.status === 503) {
        await new Promise((resolve) => window.setTimeout(resolve, delayMs));
        continue;
      }
      const errorText = await response.text();
      let detail = errorText;
      try {
        detail = JSON.parse(errorText)?.detail || errorText;
      } catch {
        // keep raw
      }
      throw new Error(String(detail || "PDF download is unavailable."));
    }
    throw new Error(
      "PDF is still generating. Wait a moment after Generate, then try Download PDF again."
    );
  }

  async function downloadReviewPdf() {
    if (!finalPreviewReady || previewStale) {
      throw new Error("Click Generate first so Download matches the Preview.");
    }
    setStatus("Preparing PDF download…");
    const pdfUrl = await ensurePreviewPdfReady();
    const fallback = `rewrite-preview-${session?.run_id || sessionId}.pdf`;
    return downloadOptimizerFile(pdfUrl, fallback, { logLabel: "preview-pdf" });
  }

  generatePreviewBtn?.addEventListener("click", () => {
    generateFinalPreview().catch(() => null);
  });

  downloadDocxBtn?.addEventListener("click", (event) => {
    event.preventDefault();
    event.stopPropagation();
    toggleDownloadMenu();
  });

  document.getElementById("downloadFormatDocx")?.addEventListener("click", async () => {
    closeDownloadMenu();
    console.info("[rewrite-workspace] Download DOCX clicked");
    try {
      setDownloadEnabled(false);
      setStatus("Downloading generated Preview DOCX…");
      const filename = await downloadReviewDocx();
      setStatus(`Downloaded ${filename}.`);
    } catch (error) {
      console.error("[rewrite-workspace] DOCX download failed:", error);
      setStatus(error.message || "DOCX download failed.", true);
    } finally {
      setDownloadEnabled(true);
    }
  });

  document.getElementById("downloadFormatPdf")?.addEventListener("click", async () => {
    closeDownloadMenu();
    console.info("[rewrite-workspace] Download PDF clicked");
    try {
      setDownloadEnabled(false);
      setStatus("Downloading generated Preview PDF…");
      const filename = await downloadReviewPdf();
      setStatus(`Downloaded ${filename}.`);
    } catch (error) {
      console.error("[rewrite-workspace] PDF download failed:", error);
      setStatus(error.message || "PDF download failed.", true);
    } finally {
      setDownloadEnabled(true);
    }
  });

  document.addEventListener("click", (event) => {
    const menu = document.getElementById("downloadMenu");
    if (!menu) return;
    if (!menu.contains(event.target)) closeDownloadMenu();
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape") closeDownloadMenu();
  });

  downloadBtn?.addEventListener("click", async () => {
    console.info("[rewrite-workspace] Download Optimized SOP clicked");
    try {
      setDownloadEnabled(false);
      setStatus("Downloading generated Preview DOCX…");
      const filename = await downloadReviewDocx();
      setStatus(`Downloaded ${filename}.`);
    } catch (error) {
      console.error("[rewrite-workspace] DOCX download failed:", error);
      setStatus(error.message || "Download failed.", true);
    } finally {
      setDownloadEnabled(true);
    }
  });

  async function bootstrap() {
    const looksPlaceholder = !sessionId || sessionId === "YOUR_SESSION_ID" || sessionId === "YOUR-SESSION-ID";
    setStatus("Loading rewrite session…");
    if (looksPlaceholder && params.get("devSession") === "1") {
      try {
        const latest = await fetchJson(`/rewrite/session/latest`);
        if (latest?.session_id) {
          const theme = params.get("theme") || "light";
          const embedded = embeddedMode ? "&embedded=1" : "";
          window.location.href = `${OPTIMIZER_API_BASE}/static/rewrite_workspace.html?session_id=${encodeURIComponent(
            latest.session_id
          )}&theme=${encodeURIComponent(theme)}&devSession=1${embedded}`;
          return;
        }
      } catch {
        // fall through
      }
    }
    if (!sessionId || sessionId === "YOUR_SESSION_ID" || sessionId === "YOUR-SESSION-ID") {
      setStatus("Rewrite session was not found. Open this page from the checklist (it will include a real session_id).", true);
      return;
    }
    try {
      session = await fetchJson(`/rewrite/session/${sessionId}`);
      outlineCollapsedParentIds = new Set();
      outlineCollapseDefaultsReady = false;
      updateLlmBlockedBanner();
      activeSectionId = String(session?.selected_section_id || session?.meta?.selected_section_id || "");
      activeOutlineId = activeSectionId;
      sectionAnalysisCache = { ...(session?.meta?.ai_section_analysis_cache || {}) };
      refreshDeveloperDiagnostics();

      renderSections();
      if (activeSectionId) {
        renderSectionWorkspace(activeSectionId);
      } else {
        showSectionWorkspace(false);
      }

      fetchJson(`/rewrite/session/${sessionId}?include_blocks=1`)
        .then((payload) => {
          originalBlocks = payload.original_blocks || originalBlocks;
          if (payload.preview_document?.paragraphs) {
            session.preview_document = payload.preview_document;
            if (activeSectionId) renderSectionWorkspace(activeSectionId);
          }
        })
        .catch((error) => console.warn("[rewrite-workspace] original blocks load failed:", error));

      if (!session?.meta?.pdf_images_ready) {
        pollPdfImagesReady();
      }

      loadLivePreview()
        .then(() => {
          if (session.suggestions_generated) {
            setStatus(
              `Rewrite workspace ready (${previewMode}). ${session.llm_suggestions?.length || 0} suggestions loaded.`
            );
          }
        })
        .catch((error) => {
          console.error("[rewrite-workspace] preview load failed:", error);
          setStatus(error.message || "Preview failed to load.", true);
        });

      if (session.suggestions_generated) {
        if (activeSectionId) {
          renderActionToolbar(activeSectionId, activeParagraphIds);
        }
        setStatus(
          `Rewrite workspace ready (${previewMode}). ${session.llm_suggestions?.length || 0} suggestions loaded.`
        );
      } else {
        setStatus("Analyzing selected section and loading edit options…");
        ensureSuggestionsReady();
      }

      finalPreviewReady = Boolean(session?.meta?.final_preview_ready);
      previewStale = Boolean(session?.meta?.preview_stale ?? !finalPreviewReady);
      setDownloadEnabled(finalPreviewReady && !previewStale);
    } catch (error) {
      setPdfPreviewLoading("", false);
      setStatus(error.message || "Could not load rewrite workspace.", true);
      if ((error?.message || "").toLowerCase().includes("was not found") && params.get("devSession") === "1") {
        try {
          const latest = await fetchJson(`/rewrite/session/latest`);
          if (latest?.session_id) {
            const theme = params.get("theme") || "light";
            const embedded = embeddedMode ? "&embedded=1" : "";
            window.location.href = `${OPTIMIZER_API_BASE}/static/rewrite_workspace.html?session_id=${encodeURIComponent(
              latest.session_id
            )}&theme=${encodeURIComponent(theme)}&devSession=1${embedded}`;
            return;
          }
        } catch {
          // fall through
        }
      }
      setStatus(error.message || "Could not load rewrite workspace.", true);
    }
  }

  showSectionWorkspace(false);
  bootstrap();
})();
