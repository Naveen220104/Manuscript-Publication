const TOP_CATEGORIES = [
      "Semantic redundancy",
      "Low information density",
      "Verbosity / wordiness",
      "Structural misfit",
      "Section-level duplication",
      "Merge content",
      "Irrelevant content",
      "Repeated definitions",
      "Flow breaks / logical discontinuity",
      "Passive voice overuse",
      "Line spacing / blank space reduction",
      "Image optimization",
      "Document Optimization",
    ];
    const LLM_REWRITE_ISSUE_TYPES = new Set([
      "semantic_redundancy",
      "low_information_density",
      "verbosity_wordiness",
      "structural_misfit",
      "section_level_duplication",
      "merge_content",
      "over_explanation",
      "irrelevant_content",
      "repeated_definitions",
      "flow_breaks",
      "passive_voice_overuse",
    ]);
    const SELECTABLE_OPTIMIZATION_ISSUE_TYPES = new Set([
      ...LLM_REWRITE_ISSUE_TYPES,
      "formatting_inefficiency",
      "image_detection",
      "table_padding",
    ]);

    const embeddedMode = document.documentElement.dataset.embedded === "true";
    const devSessionMode = document.documentElement.dataset.devSession === "true";
    const dropTitle = document.getElementById("dropTitle");
    const dropZone = document.getElementById("dropZone");
    const selectedName = document.getElementById("selectedName");
    const fileInput = document.getElementById("fileInput");
    const selectBtn = document.getElementById("selectBtn");
    const analyzeBtn = document.getElementById("analyzeBtn");
    const documentListToggle = document.getElementById("documentListToggle");
    const documentList = document.getElementById("documentList");
    const statusBox = document.getElementById("status");
    const issuesBody = document.getElementById("issuesBody");
    const searchInput = document.getElementById("searchInput");
    const severityFilter = document.getElementById("severityFilter");
    const categoryFilter = document.getElementById("categoryFilter");
    const downloadsBox = document.getElementById("downloads");
    const uploadProgress = document.getElementById("uploadProgress");
    const uploadState = document.getElementById("uploadState");
    const uploadPercent = document.getElementById("uploadPercent");
    const uploadFill = document.getElementById("uploadFill");
    const metricsSection = document.getElementById("metricsSection");
    const metricsTrack = document.getElementById("metricsTrack");
    const summaryDrawerToggle = document.getElementById("summaryDrawerToggle");
    const issueBrowser = document.getElementById("issueBrowser");
    const footerRow = document.getElementById("footerRow");
    const rewritePreview = document.getElementById("rewritePreview");
    const rewritePreviewBody = document.getElementById("rewritePreviewBody");
    const rewritePreviewActions = document.getElementById("rewritePreviewActions");
    const closePreviewBtn = document.getElementById("closePreviewBtn");
    const MAX_DOCUMENTS = 20;
    const MAX_CONCURRENT_DOCUMENTS = 5;
    const MAX_FILE_SIZE_BYTES = 200 * 1024 * 1024;
    // Mounted behind backend: /optimizer/... or nginx /api/optimizer/...
    // Standalone document_optimizer: page is /static/..., routes are at root (/analyze, /rewrite/...)
    const OPTIMIZER_API_BASE = (() => {
      const path = String(window.location.pathname || "");
      if (path.startsWith("/api/optimizer")) return "/api/optimizer";
      if (path.startsWith("/optimizer")) return "/optimizer";
      return "";
    })();
    const optimizerApiPath = (path) => `${OPTIMIZER_API_BASE}${path}`;
    const optimizerAssetPath = (url) => {
      const value = String(url || "").trim();
      if (!value) return "";
      if (value.startsWith("/api/optimizer/")) {
        return value;
      }
      if (value.startsWith("/optimizer/")) {
        return `${OPTIMIZER_API_BASE}${value.slice("/optimizer".length)}`;
      }
      return value;
    };
    let latestData = null;
    let selectedDocuments = [];
    let selectedDocumentId = null;
    let openIssueId = null;
    let llmSupportedIssueTypes = [];
    let serverLlmDefaults = null;
    let isDocumentListCollapsed = false;
    let selectedIssueIds = new Set();
    let llmReviewsByIssueKey = new Map();

    if (embeddedMode && !devSessionMode) {
      dropZone.hidden = true;
      document.querySelector(".status-actions")?.setAttribute("hidden", "");
    }

    const devSessionBanner = document.getElementById("devSessionBanner");
    if (devSessionBanner) {
      devSessionBanner.classList.toggle("is-hidden", !devSessionMode);
    }

    selectBtn.addEventListener("click", () => fileInput.click());
    analyzeBtn.addEventListener("click", () => analyzeCurrentFile());
    documentListToggle.addEventListener("click", () => {
      isDocumentListCollapsed = !isDocumentListCollapsed;
      renderDocumentList();
    });

    ["dragenter", "dragover"].forEach((eventName) => {
      dropZone.addEventListener(eventName, (event) => {
        event.preventDefault();
        dropZone.classList.add("dragging");
      });
    });

    ["dragleave", "drop"].forEach((eventName) => {
      dropZone.addEventListener(eventName, (event) => {
        event.preventDefault();
        dropZone.classList.remove("dragging");
      });
    });

    dropZone.addEventListener("drop", (event) => {
      const files = Array.from(event.dataTransfer.files || []);
      if (!files.length) return;
      handleSelectedFiles(files);
    });

    fileInput.addEventListener("change", () => handleSelectedFiles(Array.from(fileInput.files || [])));
    searchInput.addEventListener("input", () => {
      openIssueId = null;
      renderIssuesTable();
    });
    severityFilter.addEventListener("change", () => {
      openIssueId = null;
      renderIssuesTable();
    });
    categoryFilter.addEventListener("change", () => {
      openIssueId = null;
      renderIssuesTable();
    });
    document.addEventListener("click", () => closeCustomSelects());
    window.addEventListener("keydown", (event) => {
      if (event.key === "Escape") closeCustomSelects();
    });
    window.addEventListener("message", (event) => {
      const message = event.data || {};
      if (message.source !== "gxp-docs-ai-portal" || message.type !== "optimizer-load-files") {
        return;
      }

      const files = Array.from(message.files || [])
        .map((file) => {
          if (file && typeof file.name === "string" && typeof file.size === "number") {
            return file;
          }
          if (file && file.buffer && typeof file.name === "string") {
            return new File([file.buffer], file.name, {
              type: file.type || "",
              lastModified: file.lastModified || Date.now(),
            });
          }
          return null;
        })
        .filter(Boolean);
      if (!files.length) {
        return;
      }

      if (message.reset !== false) {
        selectedDocuments = [];
        selectedDocumentId = null;
        latestData = null;
        openIssueId = null;
        selectedIssueIds = new Set();
        resetUploadProgress();
      }

      const selectionResult = handleSelectedFiles(files);
      window.parent?.postMessage(
        {
          source: "gxp-docs-ai-optimizer",
          type: "optimizer-files-loaded",
          count: selectionResult.acceptedCount,
          skipped: files.length - selectionResult.acceptedCount,
          message: selectionResult.message,
        },
        "*"
      );

      if (message.autoAnalyze !== false && selectionResult.acceptedCount > 0) {
        window.setTimeout(() => {
          try {
            analyzeCurrentFile();
          } catch (error) {
            notifyPortalError(error?.message || "Document analysis could not start.");
          }
        }, 100);
      } else if (selectionResult.acceptedCount === 0) {
        notifyPortalError(selectionResult.message || "No valid documents were loaded for analysis.");
      }
    });
    window.parent?.postMessage(
      {
        source: "gxp-docs-ai-optimizer",
        type: "optimizer-ready",
      },
      "*"
    );
    summaryDrawerToggle.addEventListener("click", () => toggleSummaryDrawer());
    closePreviewBtn?.addEventListener("click", () => hideRewritePreview());
    fetchLlmDefaultConfig();
    initCustomSelect(severityFilter);
    initCustomSelect(categoryFilter);

    function handleSelectedFiles(files) {
      const accepted = [];
      let rejectedCount = 0;
      let oversizedCount = 0;
      const existingFiles = selectedDocuments.map((document) => document.file);
      const existingKeys = new Set(existingFiles.map((file) => fileKey(file)));
      let duplicateCount = 0;

      for (const file of files) {
        const lowerName = String(file?.name || "").toLowerCase();
        if (lowerName.endsWith(".pdf") || lowerName.endsWith(".docx")) {
          if (Number(file?.size || 0) > MAX_FILE_SIZE_BYTES) {
            oversizedCount += 1;
            continue;
          }
          const key = fileKey(file);
          if (existingKeys.has(key)) {
            duplicateCount += 1;
            continue;
          }
          existingKeys.add(key);
          accepted.push(file);
        } else {
          rejectedCount += 1;
        }
      }

      const availableSlots = Math.max(0, MAX_DOCUMENTS - selectedDocuments.length);
      const limitedFiles = accepted.slice(0, availableSlots);
      const ignoredCount = Math.max(0, accepted.length - limitedFiles.length);
      const newDocuments = limitedFiles.map((file, index) => ({
        id: `doc-${Date.now()}-${index + 1}`,
        file,
        status: "queued",
        data: null,
        error: "",
        progress: 0,
        phase: "Queued",
        progressDetails: {
          title: "Queued for analysis",
          detail: "Queued for analysis",
          line: "Queued for analysis",
        },
      }));
      selectedDocuments = [...selectedDocuments, ...newDocuments];
      syncInputFiles(selectedDocuments.map((document) => document.file));
      if (!selectedDocumentId) {
        selectedDocumentId = selectedDocuments[0]?.id || null;
      }
      if (newDocuments.length) {
        selectedDocumentId = newDocuments[0].id;
        latestData = null;
        openIssueId = null;
      }

      analyzeBtn.disabled = !selectedDocuments.length;
      analyzeBtn.textContent = "Analyse documents";
      analyzeBtn.className = "complete-pill";
      statusBox.textContent = buildSelectionMessage(selectedDocuments.length, rejectedCount, ignoredCount, duplicateCount, oversizedCount);
      const selectionMessage = statusBox.textContent || "";
      syncTopSelectionSummary();
      resetUploadProgress();
      renderDocumentList();
      renderSelectedDocument();
      return {
        acceptedCount: newDocuments.length,
        message: selectionMessage,
      };
    }

    function buildSelectionMessage(selectedCount, rejectedCount, ignoredCount, duplicateCount = 0, oversizedCount = 0) {
      const messages = [];
      if (rejectedCount) {
        messages.push(`${rejectedCount} file${rejectedCount === 1 ? "" : "s"} skipped because only PDF and DOCX are supported.`);
      }
      if (oversizedCount) {
        messages.push(`${oversizedCount} file${oversizedCount === 1 ? "" : "s"} skipped because the limit is 200 MB per file.`);
      }
      if (ignoredCount) {
        messages.push(`${ignoredCount} file${ignoredCount === 1 ? "" : "s"} ignored because the limit is ${MAX_DOCUMENTS} documents.`);
      }
      if (duplicateCount) {
        messages.push(`${duplicateCount} duplicate file${duplicateCount === 1 ? "" : "s"} already in the list.`);
      }
      return messages.join(" ");
    }

    function syncTopSelectionSummary() {
      const selectedDocument = getSelectedDocument();
      if (!selectedDocuments.length) {
        dropTitle.textContent = "Drop your documents here";
        selectedName.textContent = "Supports .docx and .pdf - up to 20 files, max 100MB each";
        return;
      }

      if (!selectedDocument) {
        dropTitle.textContent = "Documents ready";
        selectedName.textContent = `${selectedDocuments.length} document${selectedDocuments.length === 1 ? "" : "s"} selected - ready to analyse`;
        return;
      }

      dropTitle.textContent = selectedDocument.file.name;

      if (selectedDocument.status === "complete" && selectedDocument.data) {
        const pageCount = selectedDocument.data.page_count || 0;
        const paragraphCount = selectedDocument.data.paragraph_count || 0;
        selectedName.textContent = `${pageCount} pages - ${paragraphCount} paragraphs analysed`;
        return;
      }

      if (selectedDocument.status === "uploading") {
        selectedName.textContent = buildDocumentProgressLine(selectedDocument, true) || `${selectedDocument.file.name} - analysis in progress`;
        return;
      }

      if (selectedDocument.status === "error") {
        selectedName.textContent = selectedDocument.error || "Analysis failed.";
        return;
      }

      selectedName.textContent = `${formatBytes(selectedDocument.file.size)} - ready to analyse`;
    }

    function analyzeCurrentFile() {
      if (!selectedDocuments.length) return;

      selectedDocuments = selectedDocuments.map((document) => ({
        ...document,
        status: "queued",
        data: null,
        error: "",
        progress: 0,
        phase: "Queued",
        progressDetails: {
          title: "Queued for analysis",
          detail: "Queued for analysis",
          line: "Queued for analysis",
        },
      }));
      latestData = null;
      openIssueId = null;
      setWorking(true);
      renderDocumentList();
      renderSelectedDocument();

      analyzeDocumentsWithConcurrency(selectedDocuments.map((document) => document.id), MAX_CONCURRENT_DOCUMENTS)
        .then(() => {
          const completedCount = selectedDocuments.filter((document) => document.status === "complete").length;
          const errorCount = selectedDocuments.filter((document) => document.status === "error").length;
          statusBox.textContent = `${completedCount} of ${selectedDocuments.length} document${selectedDocuments.length === 1 ? "" : "s"} analysed.${errorCount ? ` ${errorCount} failed.` : ""}`;
        })
        .catch((error) => {
          statusBox.textContent = error.message;
        })
        .finally(() => {
          setWorking(false);
        });
    }

    function setWorking(isWorking) {
      analyzeBtn.disabled = isWorking || !selectedDocuments.length;
      selectBtn.disabled = isWorking;
      analyzeBtn.textContent = isWorking ? "Analysing..." : "Analyse documents";
      if (isWorking) {
        statusBox.textContent = "";
      } else if (!selectedDocuments.length) {
        resetUploadProgress();
      }
      syncTopSelectionSummary();
    }

    function analyzeSingleDocument(documentId) {
      updateDocumentState(documentId, {
        status: "uploading",
        error: "",
        progress: 5,
        phase: "Uploading document",
        progressDetails: buildProgressDetails({
          type: "progress",
          phase: "uploading",
          message: "Uploading document to optimizer",
          progress: 5,
        }),
      });
      const documentRecord = getDocumentById(documentId);
      if (!documentRecord?.file) {
        return Promise.resolve();
      }

      return new Promise((resolve) => {
        let settled = false;

        function finishDocument() {
          if (settled) return;
          settled = true;
          resolve();
        }

        function buildFormData() {
          const formData = new FormData();
          formData.append("file", documentRecord.file);
          return formData;
        }

        function finishWithPayload(payload) {
          updateDocumentState(documentId, {
            status: "complete",
            data: payload,
            error: "",
            progress: 100,
            phase: "Analysis complete",
            progressDetails: buildProgressDetails({
              type: "result",
              progress: 100,
              data: payload,
            }, getDocumentById(documentId)?.progressDetails),
          });
          finishDocument();
        }

        function failWithMessage(message) {
          updateDocumentState(documentId, {
            status: "error",
            data: null,
            error: message || "Analysis failed",
            progress: 100,
            phase: "Analysis failed",
            progressDetails: buildProgressDetails({
              type: "error",
              detail: message || "Analysis failed",
            }, getDocumentById(documentId)?.progressDetails),
          });
          finishDocument();
        }

        function runStandardAnalysis() {
          const fallbackRequest = new XMLHttpRequest();
          fallbackRequest.open("POST", optimizerApiPath("/analyze"));

          updateDocumentState(documentId, {
            status: "uploading",
            error: "",
            phase: "Running standard analysis",
            progressDetails: buildProgressDetails({
              type: "progress",
              phase: "standard_analysis",
              message: "Running standard analysis",
            }, getDocumentById(documentId)?.progressDetails),
          });

          fallbackRequest.upload.addEventListener("progress", (event) => {
            if (!event.lengthComputable) return;
            const uploadPercent = Math.max(20, Math.min(35, Math.round((event.loaded / event.total) * 35)));
            updateDocumentState(documentId, {
              progressDetails: buildProgressDetails({
                type: "progress",
                phase: "uploading",
                message: "Uploading document to optimizer",
                progress: uploadPercent,
              }, getDocumentById(documentId)?.progressDetails),
            });
            updateDocumentProgress(documentId, uploadPercent);
          });

          fallbackRequest.addEventListener("readystatechange", () => {
            if (fallbackRequest.readyState === XMLHttpRequest.HEADERS_RECEIVED) {
              updateDocumentState(documentId, {
                phase: "Standard analysis response received",
                progressDetails: buildProgressDetails({
                  type: "progress",
                  phase: "standard_analysis",
                  message: "Standard analysis response received",
                }, getDocumentById(documentId)?.progressDetails),
              });
            }
          });

          fallbackRequest.addEventListener("load", () => {
            let payload = {};
            try {
              payload = JSON.parse(fallbackRequest.responseText || "{}");
            } catch (error) {
              payload = {};
            }
            if (fallbackRequest.status >= 200 && fallbackRequest.status < 300) {
              finishWithPayload(payload);
              return;
            }
            failWithMessage(payload.detail || "Analysis failed");
          });

          fallbackRequest.addEventListener("error", () => {
            failWithMessage("Upload failed. Check your connection and try again.");
          });

          fallbackRequest.addEventListener("abort", () => {
            failWithMessage("Upload cancelled.");
          });

          fallbackRequest.send(buildFormData());
        }

        const request = new XMLHttpRequest();
        request.open("POST", optimizerApiPath("/analyze/stream"));
        let streamBuffer = "";
        let processedLength = 0;
        let finalPayload = null;
        let streamFailed = false;
        let streamErrorMessage = "";

        request.addEventListener("loadstart", () => {
          updateDocumentState(documentId, {
            progressDetails: buildProgressDetails({
              type: "progress",
              phase: "uploading",
              message: "Uploading document to optimizer",
              progress: 5,
            }, getDocumentById(documentId)?.progressDetails),
          });
          updateDocumentProgress(documentId, 5);
        });

        request.upload.addEventListener("progress", (event) => {
          if (!event.lengthComputable) return;
          const uploadPercent = Math.max(5, Math.min(25, Math.round((event.loaded / event.total) * 25)));
          updateDocumentState(documentId, {
            progressDetails: buildProgressDetails({
              type: "progress",
              phase: "uploading",
              message: "Uploading document to optimizer",
              progress: uploadPercent,
            }, getDocumentById(documentId)?.progressDetails),
          });
          updateDocumentProgress(documentId, uploadPercent);
        });

        function applyStreamEvent(event) {
          if (!event || typeof event !== "object") return;
          if (event.type === "progress") {
            updateDocumentState(documentId, {
              phase: event.message || event.phase || "Analysis in progress",
              progressDetails: buildProgressDetails(event, getDocumentById(documentId)?.progressDetails),
            });
            if (typeof event.progress === "number") {
              updateDocumentProgress(documentId, event.progress);
            }
            return;
          }
          if (event.type === "result") {
            finalPayload = event.data || null;
            updateDocumentState(documentId, {
              phase: "Analysis complete",
              progressDetails: buildProgressDetails(event, getDocumentById(documentId)?.progressDetails),
            });
            updateDocumentProgress(documentId, typeof event.progress === "number" ? event.progress : 100);
            return;
          }
          if (event.type === "error") {
            streamFailed = true;
            streamErrorMessage = event.detail || "Analysis failed";
            updateDocumentState(documentId, {
              status: "error",
              data: null,
              error: streamErrorMessage,
              progress: 100,
              phase: "Analysis failed",
              progressDetails: buildProgressDetails(event, getDocumentById(documentId)?.progressDetails),
            });
          }
        }

        function processStreamText(force = false) {
          const incoming = request.responseText.slice(processedLength);
          if (!incoming && !force) return;
          processedLength = request.responseText.length;
          streamBuffer += incoming;
          const lines = streamBuffer.split(/\r?\n/);
          streamBuffer = force ? "" : (lines.pop() || "");
          for (const line of lines) {
            const trimmed = line.trim();
            if (!trimmed) continue;
            try {
              applyStreamEvent(JSON.parse(trimmed));
            } catch (error) {
              // Ignore partial or malformed stream lines and let final parsing handle failures.
            }
          }
        }

        request.addEventListener("progress", () => processStreamText(false));

        request.addEventListener("load", () => {
          processStreamText(true);
          if (request.status >= 200 && request.status < 300 && finalPayload && !streamFailed) {
            finishWithPayload(finalPayload);
            return;
          }

          let payload = {};
          try {
            payload = JSON.parse(request.responseText || "{}");
          } catch (error) {
            payload = {};
          }
          if (request.status === 404 || request.status === 405) {
            runStandardAnalysis();
            return;
          }
          updateDocumentState(documentId, {
            status: "error",
            data: null,
            error: streamErrorMessage || payload.detail || "Analysis failed",
            progress: 100,
            phase: "Analysis failed",
          });
          finishDocument();
        });

        request.addEventListener("error", () => {
          updateDocumentState(documentId, {
            status: "error",
            data: null,
            error: "Upload failed. Check your connection and try again.",
            progress: 100,
            phase: "Analysis failed",
          });
          finishDocument();
        });

        request.addEventListener("abort", () => {
          updateDocumentState(documentId, {
            status: "error",
            data: null,
            error: "Upload cancelled.",
            progress: 100,
            phase: "Upload cancelled",
          });
          finishDocument();
        });

        request.send(buildFormData());
      });
    }

    async function analyzeDocumentsWithConcurrency(documentIds, concurrencyLimit) {
      const pendingIds = [...documentIds];
      const workerCount = Math.max(1, Math.min(concurrencyLimit, pendingIds.length));
      const workers = Array.from({ length: workerCount }, async () => {
        while (pendingIds.length) {
          const nextDocumentId = pendingIds.shift();
          if (!nextDocumentId) return;
          await analyzeSingleDocument(nextDocumentId);
        }
      });
      await Promise.all(workers);
    }

    function renderDashboard(data, documentRecord) {
      const pageCount = data.page_count || 0;
      const summary = normalizeSummaryMetrics(data.summary_metrics || {}, pageCount);
      const normalizedIssues = flattenIssues(data.issues || []);
      const severityCounts = deriveSeverityCounts(normalizedIssues, data.severity_counts || {});
      const total = normalizedIssues.length;
      selectedIssueIds = new Set();

      document.getElementById("totalIssues").textContent = total;
      document.getElementById("veryHighIssues").textContent = `${severityCounts.very_high || 0}`;
      document.getElementById("highIssues").textContent = `${severityCounts.high || 0}`;
      document.getElementById("mediumHighIssues").textContent = `${severityCounts.medium_high || 0}`;
      document.getElementById("mediumIssues").textContent = `${severityCounts.medium || 0}`;
      document.getElementById("lowIssues").textContent = `${severityCounts.low || 0}`;
      document.getElementById("totalPages").textContent = `${summary.total_pages || 0}`;
      document.getElementById("totalLines").textContent = `${summary.total_lines || 0}`;
      document.getElementById("estimatedPagesAfter").textContent = `${summary.estimated_total_pages_after_optimization || 0}`;
      document.getElementById("estimatedLinesAfter").textContent = `${summary.estimated_total_lines_after_optimization || 0}`;
      document.getElementById("estimatedLinesReduced").textContent = `${summary.estimated_line_saving || 0}`;
      document.getElementById("overallOptimization").textContent = `${summary.overall_optimization_percentage || 0}%`;
      analyzeBtn.textContent = "Analyse documents";
      analyzeBtn.className = "complete-pill";
      hideRewritePreview();
      showResultsShell();
      renderCategoryFilter(normalizedIssues);
      renderIssuesTable();
      downloadsBox.innerHTML = `
        <button class="export" type="button" id="applySelectedBtn" disabled>Open Interactive Rewrite Workspace</button>
        <button class="export" type="button" id="selectVisibleIssuesBtn">Select visible</button>
        <button class="export" type="button" id="clearSelectedIssuesBtn">Clear selected</button>
        <span class="selection-status" id="selectedIssueCount">0 selected</span>
        <button class="export selected-report-export" type="button" id="downloadSelectedReportBtn" disabled>Create selected report</button>
        <button class="export" type="button" id="downloadFullReportBtn">Full report</button>
        <a class="export" href="${data.json_url}">JSON</a>
      `;
      bindApplyControls();
    }

    function renderCategoryFilter(issues) {
      const categories = [...new Set([
        ...TOP_CATEGORIES,
        ...(issues || []).map((issue) => String(issue.category || "").trim()).filter(Boolean),
      ])];
      const currentValue = categoryFilter.value;
      categoryFilter.innerHTML = [
        '<option value="">All categories</option>',
        ...categories.map((category) => `<option value="${escapeHtml(category)}">${escapeHtml(category)}</option>`)
      ].join("");
      if (categories.includes(currentValue)) {
        categoryFilter.value = currentValue;
      }
      rebuildCustomSelect(categoryFilter);
    }

    function initCustomSelect(select) {
      if (!select || select.dataset.customSelectReady === "true") return;
      select.dataset.customSelectReady = "true";

      const wrapper = document.createElement("div");
      wrapper.className = "custom-select";
      wrapper.dataset.selectId = select.id || "";

      const trigger = document.createElement("button");
      trigger.type = "button";
      trigger.className = "custom-select-trigger";
      trigger.setAttribute("aria-haspopup", "listbox");
      trigger.setAttribute("aria-expanded", "false");

      const label = document.createElement("span");
      label.className = "custom-select-label";

      const chevron = document.createElement("span");
      chevron.className = "custom-select-chevron";
      chevron.setAttribute("aria-hidden", "true");
      chevron.textContent = "⌄";

      trigger.append(label, chevron);

      const menu = document.createElement("div");
      menu.className = "custom-select-menu";
      menu.setAttribute("role", "listbox");

      select.parentNode.insertBefore(wrapper, select);
      wrapper.append(select, trigger, menu);

      trigger.addEventListener("click", (event) => {
        event.stopPropagation();
        const isOpen = wrapper.classList.contains("open");
        closeCustomSelects();
        if (!isOpen) {
          wrapper.classList.add("open");
          trigger.setAttribute("aria-expanded", "true");
        }
      });

      select.addEventListener("change", () => {
        syncCustomSelect(select);
      });

      rebuildCustomSelect(select);
    }

    function rebuildCustomSelect(select) {
      const wrapper = select?.closest(".custom-select");
      if (!wrapper) return;
      const menu = wrapper.querySelector(".custom-select-menu");
      if (!menu) return;

      menu.innerHTML = Array.from(select.options).map((option) => {
        const selectedClass = option.value === select.value ? " is-selected" : "";
        return `
          <button
            type="button"
            class="custom-select-option${selectedClass}"
            role="option"
            data-value="${escapeHtml(option.value)}"
            aria-selected="${option.value === select.value ? "true" : "false"}"
          >${escapeHtml(option.textContent || "")}</button>
        `;
      }).join("");

      menu.querySelectorAll(".custom-select-option").forEach((optionButton) => {
        optionButton.addEventListener("click", (event) => {
          event.stopPropagation();
          const nextValue = optionButton.getAttribute("data-value") || "";
          if (select.value !== nextValue) {
            select.value = nextValue;
            select.dispatchEvent(new Event("change", { bubbles: true }));
          } else {
            syncCustomSelect(select);
          }
          closeCustomSelects();
        });
      });

      syncCustomSelect(select);
    }

    function syncCustomSelect(select) {
      const wrapper = select?.closest(".custom-select");
      if (!wrapper) return;
      const label = wrapper.querySelector(".custom-select-label");
      const selectedOption = select.options[select.selectedIndex];
      if (label) {
        label.textContent = selectedOption?.textContent || "";
      }
      wrapper.querySelectorAll(".custom-select-option").forEach((optionButton) => {
        const isSelected = (optionButton.getAttribute("data-value") || "") === select.value;
        optionButton.classList.toggle("is-selected", isSelected);
        optionButton.setAttribute("aria-selected", isSelected ? "true" : "false");
      });
    }

    function closeCustomSelects() {
      document.querySelectorAll(".custom-select.open").forEach((wrapper) => {
        wrapper.classList.remove("open");
        const trigger = wrapper.querySelector(".custom-select-trigger");
        if (trigger) trigger.setAttribute("aria-expanded", "false");
      });
    }

    function renderIssuesTable() {
      const issues = flattenIssues(latestData?.issues || []);
      const visibleIssues = issues.filter(matchesIssueFilters);
      if (!visibleIssues.length) {
        issuesBody.innerHTML = '<tr><td colspan="6" class="empty">No issues match the current filters.</td></tr>';
        return;
      }

      issuesBody.innerHTML = visibleIssues.map(renderIssueRows).join("");
      issuesBody.querySelectorAll(".main-row").forEach((row) => {
        row.addEventListener("click", () => toggleIssue(row.dataset.id));
      });
      issuesBody.querySelectorAll("[data-toggle-panel]").forEach((button) => {
        button.addEventListener("click", (event) => {
          event.stopPropagation();
          const panelId = button.getAttribute("data-toggle-panel");
          if (!panelId) return;
          const panel = document.getElementById(panelId);
          if (!panel) return;
          const buttonRow = button.parentElement;
          const panelGroup = buttonRow ? buttonRow.parentElement : null;
          if (buttonRow) {
            buttonRow.querySelectorAll("[data-toggle-panel]").forEach((candidate) => {
              if (candidate !== button) candidate.classList.remove("active");
            });
          }
          if (panelGroup) {
            panelGroup.querySelectorAll(".solution-panel").forEach((candidate) => {
              if (candidate !== panel) candidate.classList.remove("open");
            });
          }
          const isOpen = panel.classList.toggle("open");
          button.classList.toggle("active", isOpen);
        });
      });
      issuesBody.querySelectorAll("[data-llm-review]").forEach((button) => {
        button.addEventListener("click", async (event) => {
          event.stopPropagation();
          const issueId = button.getAttribute("data-llm-review");
          if (!issueId) return;
          await requestLlmReview(issueId, button);
        });
      });
      issuesBody.querySelectorAll("[data-issue-select]").forEach((checkbox) => {
        checkbox.addEventListener("click", (event) => event.stopPropagation());
        checkbox.addEventListener("change", (event) => {
          event.stopPropagation();
          const issueId = checkbox.getAttribute("data-issue-select");
          if (!issueId) return;
          if (checkbox.checked) {
            selectedIssueIds.add(issueId);
          } else {
            selectedIssueIds.delete(issueId);
          }
          updateSelectedIssueControls();
        });
      });

      if (openIssueId) {
        const detailsRow = document.getElementById(`exp-${openIssueId}`);
        const chevron = document.getElementById(`chev-${openIssueId}`);
        if (detailsRow) detailsRow.classList.add("open");
        if (chevron) chevron.classList.add("open");
      }
    }

    function flattenIssues(issues) {
      return (issues || []).map((issue, index) => {
        const normalizedIssueType = normalizeIssueType(issue.issue_type || "");
        const normalizedCategory = normalizeCategoryTitle(issue.category_title || topCategoryForIssue(normalizedIssueType));
        const displayIssue = normalizeLanguageIssueEvidence(issue, normalizedIssueType);
        if (!displayIssue) {
          return null;
        }
        const spacingSubtype = normalizedIssueType === "formatting_inefficiency"
          ? spacingSubtypeLabel(displayIssue)
          : "";
        const normalizedSeverity = effectiveSeverity(displayIssue, normalizedIssueType);
        const flattenedIssue = {
          id: `issue-${index + 1}`,
          index: index + 1,
          issue_type: normalizedIssueType,
          category: normalizedCategory,
          subcategory: spacingSubtype || displayIssue.category_description || categoryDescriptionForIssue(normalizedIssueType) || issueLabel(normalizedIssueType),
          severity: normalizedSeverity,
          severityClass: severityClassForLabel(normalizedSeverity),
          location: issueLocation(displayIssue),
          locationText: issueLocationText(displayIssue),
          signal: issueSignal(displayIssue),
          evidence: cleanText(displayIssue.original_text || ""),
          comparedText: displayIssue.duplicate_of?.text || "",
          metric: metricForIssue(displayIssue),
          spacingPriority: spacingPriority(displayIssue),
          action: actionCopy(actionLabelForIssue({ ...displayIssue, issue_type: normalizedIssueType })),
          actionRaw: actionLabelForIssue({ ...displayIssue, issue_type: normalizedIssueType }),
          techniques: Array.isArray(displayIssue.techniques) && displayIssue.techniques.length ? normalizeTechniques(displayIssue.techniques) : techniquesForIssue(normalizedIssueType),
          steps: Array.isArray(displayIssue.detection_steps) && displayIssue.detection_steps.length ? displayIssue.detection_steps : stepsForIssue({ ...displayIssue, issue_type: normalizedIssueType }),
          llmAssisted: Boolean(displayIssue.llm_assisted),
          solution: solutionForIssue({ ...displayIssue, issue_type: normalizedIssueType }),
          recommendation: displayIssue.recommended_action || "",
          issue: displayIssue,
        };
        const cachedReview = llmReviewsByIssueKey.get(issueStableKey(flattenedIssue));
        if (cachedReview) {
          flattenedIssue.llmReview = cachedReview;
          flattenedIssue.issue.llm_review = cachedReview;
          flattenedIssue.issue.auto_llm_review = cachedReview;
          flattenedIssue.issue.rewritten_text = coerceLlmTextField(cachedReview.final_solution || cachedReview.rewritten_text || "");
        }
        return flattenedIssue;
      }).filter((issue) => Boolean(issue?.category)).sort((left, right) => {
        if (left.issue_type === "formatting_inefficiency" && right.issue_type === "formatting_inefficiency") {
          const spacingDelta = Number(left.spacingPriority || 0) - Number(right.spacingPriority || 0);
          if (spacingDelta !== 0) return spacingDelta;
        }
        const severityDelta = severitySortRank(left.severity) - severitySortRank(right.severity);
        if (severityDelta !== 0) return severityDelta;
        if (left.location.page_number !== right.location.page_number) {
          return Number(left.location.page_number || 0) - Number(right.location.page_number || 0);
        }
        if (left.location.line_number !== right.location.line_number) {
          return Number(left.location.line_number || 0) - Number(right.location.line_number || 0);
        }
        return Number(left.location.paragraph_number || 0) - Number(right.location.paragraph_number || 0);
      }).map((issue, index) => ({
        ...issue,
        index: index + 1,
      }));
    }

    function matchesIssueFilters(issue) {
      const search = cleanText(searchInput.value).toLowerCase();
      if (severityFilter.value && issue.severity !== severityFilter.value) {
        return false;
      }
      if (categoryFilter.value && issue.category !== categoryFilter.value) {
        return false;
      }
      if (!search) return true;
      const haystack = [
        issue.category,
        issue.subcategory,
        issue.severity,
        issue.signal,
        issue.evidence,
        issue.comparedText,
        issue.solution,
        issue.locationText,
        issue.techniques.join(" "),
      ].join(" ").toLowerCase();
      return haystack.includes(search);
    }

    function renderIssueRows(issue) {
      const pills = issue.techniques.map((technique) => `<span class="pill">${escapeHtml(technique)}</span>`).join("");
      const evidenceTechniquePills = issue.techniques.map((technique) => `<span class="pill">${escapeHtml(technique)}</span>`).join("");
      const canApply = isSelectableOptimizationIssue(issue);
      const checked = canApply && selectedIssueIds.has(issue.id) ? "checked" : "";
      const disabled = canApply ? "" : "disabled";
      const title = canApply ? "Select issue for document optimization" : "This issue type is not enabled for document generation";
      return `
        <tr class="main-row" data-id="${escapeHtml(issue.id)}">
          <td class="compact">
            <input class="issue-select" type="checkbox" ${checked} ${disabled} title="${escapeHtml(title)}" aria-label="Select issue ${issue.index}" data-issue-select="${escapeHtml(issue.id)}">
          </td>
          <td class="compact"><span class="chev" id="chev-${escapeHtml(issue.id)}">&#8250;</span></td>
          <td class="compact" style="color: var(--muted);">${issue.index}</td>
          <td>
            <div class="issue-title">${escapeHtml(issue.category)}</div>
            <div class="issue-subline">${escapeHtml(issue.subcategory)} - ${escapeHtml(issue.locationText)}</div>
            <div class="meta-pills">${pills}</div>
          </td>
          <td class="compact"><span class="badge ${escapeHtml(issue.severityClass)}">${escapeHtml(issue.severity)}</span></td>
          <td class="signal-cell">${escapeHtml(trimEvidence(issue.evidence || issue.signal))}</td>
        </tr>
        <tr class="exp-row" id="exp-${escapeHtml(issue.id)}">
          <td colspan="6" class="exp-cell">
            <div class="exp-grid">
              <div class="exp-block">
                <h4>Evidence</h4>
                ${expandedEvidenceHtml(issue)}
                <div class="meta-pills">
                  <span class="pill">${escapeHtml(issue.metric)}</span>
                  <span class="pill">${escapeHtml(issue.action)}</span>
                  <span class="pill">${escapeHtml(issue.llmAssisted ? "LLM-assisted category" : "Heuristic category")}</span>
                </div>
                <div class="meta-label">Techniques Used</div>
                <div class="meta-pills">${evidenceTechniquePills}</div>
              </div>
              <div class="exp-block">
                <h4>Recommendation context</h4>
                <div class="llm-result-text">${escapeHtml(recommendationContext(issue))}</div>
                ${solutionPanelHtml(issue)}
                <div class="solution-panel open" id="llm-panel-${escapeHtml(issue.id)}">
                  <div class="meta-pills">
                    <span class="pill">${escapeHtml(issue.llmAssisted ? "Enabled for LLM review" : "Optional LLM review")}</span>
                    <span class="pill">${escapeHtml(issue.actionRaw)}</span>
                  </div>
                  <button class="llm-btn" type="button" data-llm-review="${escapeHtml(issue.id)}">LLM Rewrite</button>
                  <div class="llm-result" id="llm-result-${escapeHtml(issue.id)}" hidden></div>
                </div>
              </div>
            </div>
          </td>
        </tr>
      `;
    }

    function solutionPanelHtml(issue) {
      const issueKind = (issue.issue?.image_issue_kind || issue.image_issue_kind || "").toString();
      const solutionImages = Array.isArray(issue.issue?.solution_images)
        ? issue.issue.solution_images.filter((image) => Boolean(image?.url))
        : [];
      if (!solutionImages.length) {
        const evidenceImages = Array.isArray(issue.issue?.evidence_images)
          ? issue.issue.evidence_images.filter((image) => Boolean(image?.url))
          : [];
        if ((issue.issue_type || "") === "image_detection" && issueKind === "side_by_side" && evidenceImages.length >= 2) {
          return `
            <div class="meta-label">Suggested solution</div>
            <div class="solution-hint">Previewing the recommended two-column layout using the current evidence images.</div>
            <div class="image-evidence-grid image-solution-grid image-solution-grid--side-by-side">
              ${evidenceImages.slice(0, 3).map((image, index) => `
                <figure class="image-evidence-item image-solution-item">
                  <img src="${escapeHtml(optimizerAssetPath(image.url))}" alt="${escapeHtml(image.caption || `Solution preview ${index + 1}`)}" />
                  <figcaption>${escapeHtml(image.caption || `Solution preview ${index + 1}`)}</figcaption>
                </figure>
              `).join("")}
            </div>
          `;
        }
        if ((issue.issue_type || "") === "image_detection" && issueKind === "crop") {
          return `<div class="solution-hint">No cropped preview was generated for this image in the current run.</div>`;
        }
        return "";
      }
      const solutionClass = issueKind === "side_by_side"
        ? "image-solution-grid--composite"
        : issueKind === "crop"
          ? "image-solution-grid--crop"
          : "";
      return `
        <div class="meta-label">Suggested solution</div>
        <div class="image-evidence-grid image-solution-grid ${solutionClass}">
          ${solutionImages.map((image, index) => `
            <figure class="image-evidence-item image-solution-item">
              <img src="${escapeHtml(optimizerAssetPath(image.url))}" alt="${escapeHtml(image.caption || `Solution image ${index + 1}`)}" />
              <figcaption>${escapeHtml(image.caption || `Solution image ${index + 1}`)}</figcaption>
            </figure>
          `).join("")}
        </div>
      `;
    }

    function toggleIssue(issueId) {
      const detailsRow = document.getElementById(`exp-${issueId}`);
      const chevron = document.getElementById(`chev-${issueId}`);
      if (!detailsRow) return;
      const isOpen = detailsRow.classList.contains("open");
      issuesBody.querySelectorAll(".exp-row.open").forEach((row) => row.classList.remove("open"));
      issuesBody.querySelectorAll(".chev.open").forEach((item) => item.classList.remove("open"));
      if (isOpen) {
        openIssueId = null;
        return;
      }
      detailsRow.classList.add("open");
      if (chevron) chevron.classList.add("open");
      openIssueId = issueId;
    }

    function issueLocation(issue) {
      return {
        page_number: issue.page_number || "-",
        line_number: issue.line_number || "-",
        line_end_number: issue.line_end_number || issue.line_number || "-",
        paragraph_number: issue.paragraph_number || "-",
      };
    }

    function issueLocationText(issue) {
      const startLine = issue.line_number || "-";
      const endLine = issue.line_end_number || startLine;
      const lineLabel = startLine === endLine ? `Line ${startLine}` : `Lines ${startLine}-${endLine}`;
      return `Page ${issue.page_number || "-"}, ${lineLabel}, Paragraph ${issue.paragraph_number || "-"}`;
    }

    function issueSignal(issue) {
      const metric = metricForIssue(issue);
      const evidence = trimEvidence(issue.original_text || "");
      return metric === "-" ? evidence : `${metric} - ${evidence}`;
    }

    function metricForIssue(issue) {
      return issue.metric || issueMetricFromRawIssue(issue);
    }

    function issueMetricFromRawIssue(issue) {
      if (issue.issue_type === "formatting_inefficiency" && issue.measured_gap_points != null) {
        const label = spacingSubtypeLabel(issue);
        return `${label}: ${Number(issue.measured_gap_points).toFixed(1)} pt gap`;
      }
      if (issue.similarity != null) return `${Number(issue.similarity * 100).toFixed(1)}% match`;
      if (issue.word_count != null) return `${issue.word_count} words`;
      if (issue.body_line_count != null) return `${issue.body_line_count} body lines`;
      if (issue.short_paragraph_count != null) return `${issue.short_paragraph_count} short paragraphs`;
      if (issue.short_bullet_count != null) return `${issue.short_bullet_count} short bullets`;
      if (issue.thin_section_count != null) return `${issue.thin_section_count} thin sections`;
      if (issue.confidence_score != null) return `${Math.round(Number(issue.confidence_score || 0) * 100)}% confidence`;
      if (issue.heading_depth != null) return `Heading level ${issue.heading_depth}`;
      return "-";
    }

    function spacingSubtypeLabel(issue) {
      const label = String(issue.spacing_subtype_label || "").trim();
      if (label) return label;
      const kind = String(issue.spacing_issue_kind || "").trim();
      if (kind === "section_block_gap") return "Section gap";
      if (kind === "bottom_page_space") return "Bottom page space";
      return "Manual/blank paragraph spacing";
    }

    function spacingPriority(issue) {
      if (issue.issue_type !== "formatting_inefficiency") return 10;
      if (Number.isFinite(Number(issue.spacing_priority))) return Number(issue.spacing_priority);
      const kind = String(issue.spacing_issue_kind || "").trim();
      if (kind === "section_block_gap") return 0;
      if (kind === "bottom_page_space") return 2;
      return 1;
    }

    function actionCopy(value) {
      if (value === "Convert") return "Convert";
      if (value === "Tighten") return "Tighten";
      if (value === "Reference") return "Reference";
      return value || "Review";
    }

    function actionLabelForIssue(issue) {
      const issueType = issue.issue_type || "";
      if (issueType === "semantic_redundancy") return "Merge";
      if (issueType === "section_level_duplication") return "Merge";
      if (issueType === "merge_content") return "Merge";
      if (issueType === "low_information_density" || issueType === "verbosity_wordiness" || issueType === "over_explanation" || issueType === "passive_voice_overuse") return "Rewrite";
      if (issueType === "structural_misfit") return "Convert";
      if (issueType === "formatting_inefficiency") return "Tighten";
      if (issueType === "image_detection") return "Optimize";
      if (issueType === "table_padding") return "Tighten";
      if (issueType === "irrelevant_content") return "Remove";
      if (issueType === "repeated_definitions") return "Merge";
      if (issueType === "flow_breaks") return "Reorder";
      return "Review";
    }

    function issueLabel(issueType) {
      return String(issueType || "").replaceAll("_", " ").replace(/\b\w/g, (char) => char.toUpperCase());
    }

    function normalizeIssueType(issueType) {
      const map = {
        duplicate_paragraph: "semantic_redundancy",
        semantic_redundancy: "semantic_redundancy",
        low_information_density: "low_information_density",
        verbose_sentence: "verbosity_wordiness",
        verbosity_wordiness: "verbosity_wordiness",
        table_or_list_candidate: "structural_misfit",
        table_candidate: "structural_misfit",
        structural_misfit: "structural_misfit",
        section_level_duplication: "section_level_duplication",
        merge_content: "merge_content",
        over_explanation: "verbosity_wordiness",
        irrelevant_content: "irrelevant_content",
        repeated_definitions: "repeated_definitions",
        flow_breaks: "flow_breaks",
        passive_voice_overuse: "passive_voice_overuse",
        formatting_inefficiency: "formatting_inefficiency",
        image_detection: "image_detection",
        table_padding: "table_padding",
      };
      return map[String(issueType || "").trim()] || "";
    }

    function normalizeCategoryTitle(categoryTitle) {
      const map = {
        "Semantic redundancy": "Semantic redundancy",
        "Low information density": "Low information density",
        "Verbosity / wordiness": "Verbosity / wordiness",
        "Structural misfit": "Structural misfit",
        "Section-level duplication": "Section-level duplication",
        "Merge content": "Merge content",
        "Over-explanation": "Verbosity / wordiness",
        "Irrelevant content": "Irrelevant content",
        "Repeated definitions": "Repeated definitions",
        "Flow breaks / logical discontinuity": "Flow breaks / logical discontinuity",
        "Passive voice overuse": "Passive voice overuse",
        "Line spacing / blank space reduction": "Line spacing / blank space reduction",
        "Image detection": "Image optimization",
        "Image optimization": "Image optimization",
        "Table padding": "Table padding",
        "Duplicate Content & Repeated Sections": "Semantic redundancy",
        "Verbose Writing & Passive Voice": "Verbosity / wordiness",
        "Table/List Conversion Candidates": "Structural misfit",
        "Section Fragmentation & Heading Structure": "Section-level duplication",
        "Formatting Inefficiencies & Annex Misuse": "Line spacing / blank space reduction",
        "Document Optimization": "Document Optimization",
      };
      const trimmedTitle = String(categoryTitle || "").trim();
      return map[trimmedTitle] ?? trimmedTitle ?? "Document Optimization";
    }

    function normalizeSeverityLabel(label) {
      const value = String(label || "").trim();
      if (value === "Very High" || value === "High" || value === "Medium-High" || value === "Medium" || value === "Medium-Low" || value === "Low") {
        return value;
      }
      return "Medium";
    }

    function effectiveSeverity(issue, normalizedIssueType) {
      if (normalizedIssueType === "verbosity_wordiness") {
        return "Very High";
      }
      return issue.severity ? normalizeSeverityLabel(issue.severity) : severityForIssue(normalizedIssueType);
    }

    function topCategoryForIssue(issueType) {
      const map = {
        semantic_redundancy: "Semantic redundancy",
        low_information_density: "Low information density",
        verbosity_wordiness: "Verbosity / wordiness",
        structural_misfit: "Structural misfit",
        section_level_duplication: "Section-level duplication",
        merge_content: "Merge content",
        over_explanation: "Verbosity / wordiness",
        irrelevant_content: "Irrelevant content",
        repeated_definitions: "Repeated definitions",
        flow_breaks: "Flow breaks / logical discontinuity",
        passive_voice_overuse: "Passive voice overuse",
        formatting_inefficiency: "Line spacing / blank space reduction",
        image_detection: "Image optimization",
        table_padding: "Table padding",
      };
      return map[issueType] || "";
    }

    function categoryDescriptionForIssue(issueType) {
      const map = {
        semantic_redundancy: "Same idea expressed multiple times with slight wording changes",
        low_information_density: "High word count with low unique informational value",
        verbosity_wordiness: "Unnecessarily long or over-explained content that can be shortened",
        structural_misfit: "Dense prose that should be a table or list",
        section_level_duplication: "Entire sections overlapping in intent",
        merge_content: "Short bullet runs or thin sections that can be merged or grouped",
        over_explanation: "Simple concepts explained with more detail than needed",
        irrelevant_content: "Content not aligned to the document goal",
        repeated_definitions: "Same term defined multiple times across doc",
        flow_breaks: "Poor sequencing causing repetition elsewhere",
        passive_voice_overuse: "Indirect constructions inflating sentence length",
        formatting_inefficiency: "Extra line spacing, blank space, or manual breaks that waste page space",
        image_detection: "Screenshots contain removable blank workspace, or related screenshots are stacked vertically but can be placed side by side",
        table_padding: "Table cells or internal gutters use more space than needed and can be tightened",
      };
      return map[issueType] || "";
    }

    function severityForIssue(issueType) {
      const map = {
        semantic_redundancy: "Very High",
        low_information_density: "Very High",
        verbosity_wordiness: "Very High",
        structural_misfit: "High",
        section_level_duplication: "High",
        merge_content: "Very High",
        over_explanation: "Very High",
        irrelevant_content: "High",
        repeated_definitions: "High",
        flow_breaks: "Medium-High",
        passive_voice_overuse: "Medium-High",
        formatting_inefficiency: "High",
        image_detection: "High",
        table_padding: "High",
      };
      return map[issueType] || "Medium";
    }

    function severityClassForLabel(label) {
      const map = {
        "Very High": "b-vh",
        "High": "b-h",
        "Medium-High": "b-mh",
        "Medium": "b-m",
        "Medium-Low": "b-m",
        "Low": "b-l",
      };
      return map[label] || "b-m";
    }

    function techniquesForIssue(issueType) {
      const map = {
        semantic_redundancy: ["SBERT embeddings", "Cosine similarity", "Section-context rewrite"],
        low_information_density: ["TF-IDF scoring", "Token entropy", "Unique token ratio", "Compression rewrite"],
        verbosity_wordiness: ["Sentence length threshold", "Filler phrase detection", "Concise rewrite"],
        structural_misfit: ["Label-value pattern detection", "Enumeration detection", "Structure conversion rewrite"],
        section_level_duplication: ["Section embeddings", "Hierarchical overlap comparison", "Consolidation rewrite"],
        merge_content: ["combine_bullets", "merge_sections"],
        over_explanation: ["Concept complexity classification", "Explanation length benchmark", "Disproportion check"],
        irrelevant_content: ["Objective embedding", "Section-to-objective similarity", "Low-similarity validation"],
        repeated_definitions: ["Entity extraction", "Definition pattern mapping", "Definition consolidation"],
        flow_breaks: ["Coherence scoring", "Topic-jump distance", "Logical reorder suggestion"],
        passive_voice_overuse: ["POS tagging", "Dependency parsing", "Active-voice rewrite"],
        image_detection: ["Image Crop", "Side by Side Images"],
        table_padding: ["OOXML table margin scan", "PDF table gutter analysis", "Layout compaction guidance"],
      };
      return map[issueType] || ["Review"];
    }

    function normalizeTechniques(techniques) {
      const normalized = (techniques || [])
        .map((technique) => String(technique || "").trim())
        .filter(Boolean);
      return normalized.length ? [...new Set(normalized)] : ["Review"];
    }

    function severitySortRank(label) {
      const order = {
        "Very High": 0,
        "High": 1,
        "Medium-High": 2,
        "Medium": 3,
        "Medium-Low": 4,
        "Low": 5,
      };
      return order[label] ?? 99;
    }

    function stepsForIssue(issue) {
      const issueType = issue.issue_type || "";
      if (issueType === "semantic_redundancy") {
        return [
          "Generate sentence/paragraph embeddings (SBERT).",
          "Compute cosine similarity matrix across all segments.",
          "Cluster pairs with similarity above 0.85.",
          "LLM confirms mergeability: Do these convey identical intent?",
        ];
      }
      if (issueType === "low_information_density") {
        return [
          "Compute TF-IDF scores per paragraph.",
          "Measure entropy and unique token ratio.",
          "Flag low-density paragraphs.",
          "LLM rewrite: Compress without losing meaning in 40% fewer words.",
        ];
      }
      if (issueType === "verbosity_wordiness") {
        return [
          "Flag sentences longer than 25 words.",
          "Detect filler phrases via rule-based list.",
          "LLM compression retaining all entities and actions.",
        ];
      }
      if (issueType === "structural_misfit") {
        return [
          "Detect enumerations via regex (first, second, etc.).",
          "LLM classifies whether paragraph should become table or list.",
          "Auto-transform using schema extraction.",
        ];
      }
      if (issueType === "section_level_duplication") {
        return [
          "Generate section-level embeddings.",
          "Hierarchical clustering of sections.",
          "LLM summarizes each section.",
          "Compare summaries for overlap.",
        ];
      }
      if (issueType === "merge_content") {
        return [
          "combine_bullets: detect runs of 5 or more short bullet or numbered lines.",
          "Require each bullet line to be 14 words or fewer.",
          "merge_sections: detect multiple sections with less than 500 characters of body content.",
          "Recommend merging related points, grouping under fewer headings, or using compact tables.",
        ];
      }
      if (issueType === "over_explanation") {
        return [
          "Identify concept complexity via LLM (basic vs advanced).",
          "Compare explanation length to benchmark.",
          "LLM: Is this explanation disproportionate to concept complexity?",
        ];
      }
      if (issueType === "irrelevant_content") {
        return [
          "Define document objective vector via embedding.",
          "Compute similarity of each section to the objective.",
          "Flag low-similarity sections and validate with LLM.",
        ];
      }
      if (issueType === "repeated_definitions") {
        return [
          "Extract entities and definition patterns.",
          "Map term-definition pairs across document.",
          "Flag duplicate definitions and suggest consolidation.",
        ];
      }
      if (issueType === "flow_breaks") {
        return [
          "LLM coherence scoring between adjacent sections.",
          "Detect topic jumps via embedding distance.",
          "Suggest reordering based on logical flow.",
        ];
      }
      if (issueType === "passive_voice_overuse") {
        return [
          "POS tagging and dependency parsing.",
          "Detect passive voice structures (is/was + past participle).",
          "Rewrite with LLM using active voice constraint.",
        ];
      }
      if (issueType === "formatting_inefficiency") {
        return [
          "Scan for manual page breaks and isolated short paragraphs.",
          "Detect spacing-heavy runs that consume page space without adding content.",
          "Tighten layout only where readability and compliance meaning remain unchanged.",
        ];
      }
      if (issueType === "image_detection") {
        if ((issue.image_issue_kind || "") === "side_by_side") {
          return [
            "Side by Side Images: Related screenshots are stacked vertically but can be placed side by side.",
            "Check whether multiple image blocks appear close together.",
            "Check section heading and nearby text for both images.",
            "Recommend a side-by-side layout only when readability is not reduced.",
          ];
        }
        return [
          "Image Crop: Screenshots contain removable blank right-side or bottom-side workspace.",
          "Estimate the empty workspace background from the right-side or bottom-side region.",
          "Find the useful content boundary and removable blank workspace.",
          "Generate a cropped solution image when the removed area is meaningful.",
        ];
      }
      if (issueType === "table_padding") {
        return [
          "Inspect table-wide cell margins and per-cell padding settings.",
          "Check PDF table geometry for unusually wide internal gutters between adjacent cells.",
          "Flag tables whose internal spacing is generous enough to waste page space.",
          "Recommend tighter padding while keeping the same table content and readability.",
        ];
      }
      return [
        `Inspect the issue at ${issueLocationText(issue)}.`,
        "Confirm why it was flagged from the source text.",
        "Apply the recommended action to reduce unnecessary space or repetition.",
        "Re-run analysis to confirm the issue is resolved.",
      ];
    }

    function expandedEvidence(issue) {
      if (issue.issue_type === "semantic_redundancy") {
        const duplicate = issue.issue.duplicate_of || {};
        const duplicateStartLine = duplicate.line_number || "-";
        const duplicateEndLine = duplicate.line_end_number || duplicateStartLine;
        const duplicateLineLabel = duplicateStartLine === duplicateEndLine
          ? `Line ${duplicateStartLine}`
          : `Lines ${duplicateStartLine}-${duplicateEndLine}`;
        return [
          `Sentence A (${issue.locationText})`,
          issue.evidence || "Unavailable",
          "",
          `Sentence B (Page ${duplicate.page_number || "-"}, ${duplicateLineLabel}, Paragraph ${duplicate.paragraph_number || "-"})`,
          issue.comparedText || "Compared sentence text unavailable in this report."
        ].join("\n");
      }
      if (issue.issue_type === "formatting_inefficiency") {
        const source = issue.issue || {};
        return [
          `${spacingSubtypeLabel(source)} (${issue.locationText})`,
          "",
          issue.evidence || "Unavailable",
        ].filter((line) => line !== "").join("\n");
      }
      return issue.evidence || "No evidence captured.";
    }

    function expandedEvidenceHtml(issue) {
      const images = Array.isArray(issue.issue?.evidence_images)
        ? issue.issue.evidence_images.filter((image) => Boolean(image?.url))
        : [];
      if (issue.issue_type === "merge_content") {
        return `<div class="code-eg">${escapeHtml(formatMergeEvidenceForDisplay(expandedEvidence(issue)))}</div>`;
      }
      if (images.length) {
        const imageGrid = (items, labelPrefix) => `
          <div class="image-evidence-grid">
            ${items.map((image, index) => `
              <figure class="image-evidence-item">
                <img src="${escapeHtml(optimizerAssetPath(image.url))}" alt="${escapeHtml(image.caption || `${labelPrefix} ${index + 1}`)}" />
                <figcaption>${escapeHtml(image.caption || `${labelPrefix} ${index + 1}`)}</figcaption>
              </figure>
            `).join("")}
          </div>
        `;
        const imageHtml = `
          <div class="meta-label">Evidence images</div>${imageGrid(images, "Evidence image")}
        `;
        const reason = issue.issue?.reason ? `<div class="llm-result-text">${escapeHtml(String(issue.issue.reason || ""))}</div>` : "";
        return `${imageHtml}${reason || `<div class="code-eg">${escapeHtml(expandedEvidence(issue))}</div>`}`;
      }
      return `<div class="code-eg">${escapeHtml(expandedEvidence(issue))}</div>`;
    }

    function solutionForIssue(item) {
      const evidence = cleanText(item.evidence || item.original_text || "");
      const action = item.action_label || actionLabelForIssue(item);
      const duplicate = item.duplicate_of || {};

      if (item.issue_type === "semantic_redundancy") {
        return buildDuplicateSolution(evidence, duplicate.text || "");
      }

      if (item.issue_type === "low_information_density") {
        const rewrite = rewriteVerboseSentence(evidence);
        return [
          "Compressed paragraph suggestion:",
          `"${rewrite}"`,
          "Keep only distinct facts, actions, and required qualifiers."
        ].join("\n");
      }

      if (item.issue_type === "verbosity_wordiness") {
        const rewrite = rewriteVerboseSentence(evidence);
        return [
          "Rewritten sentence:",
          `"${rewrite}"`,
          `What changed: ${describeRewrite(evidence, rewrite)}`
        ].join("\n");
      }

      if (item.issue_type === "structural_misfit") {
        const structuredPreview = buildStructuredSuggestion(evidence);
        return [
          structuredPreview.title,
          structuredPreview.body,
          `Source text: "${evidence}"`
        ].join("\n");
      }

      if (item.issue_type === "section_level_duplication") {
        return [
          "Combine the overlapping sections into one clear section.",
          "Keep one section title and one consolidated explanation of the shared intent."
        ].join("\n");
      }
      if (item.issue_type === "merge_content") {
        if ((item.merge_content_kind || "") === "combine_bullets") {
          return [
            "Merge-content suggestion:",
            item.suggested_text || "Group related short bullets into fewer compact lines or a small table.",
            "Keep every action, but reduce one-line bullet stacking where the points belong together."
          ].join("\n");
        }
        return [
          "Merge-section suggestion:",
          "Combine related micro-sections under a parent heading.",
          "Use sub-bullets instead of separate headings for one-paragraph topics."
        ].join("\n");
      }
      if (item.issue_type === "over_explanation") {
        return "Shorten the explanation to only the minimum detail needed for the concept and task.";
      }
      if (item.issue_type === "irrelevant_content") {
        return "Remove this low-alignment content or move it out of the core document flow.";
      }
      if (item.issue_type === "repeated_definitions") {
        return "Keep one authoritative definition and cross-reference it instead of redefining the term.";
      }
      if (item.issue_type === "flow_breaks") {
        return "Reorder or tighten this section so the document topic sequence stays consistent.";
      }
      if (item.issue_type === "passive_voice_overuse") {
        const rewrite = rewriteVerboseSentence(evidence);
        return [
          "Active-voice rewrite:",
          `"${rewrite}"`,
          "Name the actor directly and shorten the sentence."
        ].join("\n");
      }
      if (item.issue_type === "formatting_inefficiency") {
        return [
          "Spacing-tightened suggestion:",
          "Combine short standalone lines where possible, remove unnecessary blank lines, and avoid manual page breaks unless the format requires them.",
          `Source text: "${evidence || "Spacing/layout issue detected at this location."}"`
        ].join("\n");
      }
      if (item.issue_type === "image_detection" && (item.image_issue_kind || "") === "side_by_side") {
        return [
          "Suggested layout:",
          item.suggested_layout || "Keep these related images side by side in a two-column layout.",
          "These images can be kept side by side when readability is preserved.",
          `Reason: ${item.reason || "These images appear close together and can likely share a row."}`
        ].join("\n");
      }
      if (item.issue_type === "image_detection" && (item.image_issue_kind || "") === "crop") {
        const removedPercent = Number(item.removed_fraction || 0) > 0
          ? `${Math.round(Number(item.removed_fraction || 0) * 100)}%`
          : "a meaningful amount of";
        return [
          "Suggested image optimization:",
          "Use the cropped solution image instead of the original screenshot.",
          `The crop removes about ${removedPercent} blank workspace while preserving the active content.`,
          `Reason: ${item.reason || "The screenshot contains removable blank right or bottom workspace."}`
        ].join("\n");
      }
      if (item.issue_type === "table_padding") {
        return [
          "Suggested table optimization:",
          "Reduce cell margins and internal gutters so the table occupies less page area.",
          "Keep the same rows, columns, and wording while tightening whitespace inside the table.",
          `Reason: ${item.reason || "The table appears to use more internal spacing than necessary."}`,
        ].join("\n");
      }
      return item.recommended_action || "Review this issue and apply the recommended action.";
    }

    function recommendationContext(issue) {
      const issueType = issue.issue_type || "";
      if (issueType === "semantic_redundancy") {
        return "This content appears to repeat the same idea with overlapping intent.";
      }
      if (issueType === "low_information_density") {
        return "This paragraph appears word-heavy relative to the amount of distinct information it carries.";
      }
      if (issueType === "verbosity_wordiness") {
        return "This sentence is longer than necessary and can be shortened without changing meaning.";
      }
      if (issueType === "structural_misfit") {
        return "This dense prose may be easier to read as a table or bullet list.";
      }
      if (issueType === "section_level_duplication") {
        return "These sections appear to overlap in purpose and may be better combined.";
      }
      if (issueType === "merge_content") {
        return "This content uses many short bullets or small sections that can likely be grouped more compactly.";
      }
      if (issueType === "over_explanation") {
        return "This content appears to explain a simple concept in more detail than the document needs.";
      }
      if (issueType === "irrelevant_content") {
        return "This content appears weakly aligned to the document's main goal.";
      }
      if (issueType === "formatting_inefficiency") {
        return "This location appears to use more vertical space than needed because of line spacing, blank lines, or manual breaks.";
      }
      if (issueType === "image_detection" && (issue.image_issue_kind || "") === "side_by_side") {
        return "These related images appear stacked vertically. They can be kept side by side when readability is preserved, which should reduce vertical space and keep the visual context together.";
      }
      if (issueType === "image_detection" && (issue.image_issue_kind || "") === "crop") {
        return "This screenshot appears to include blank right or bottom workspace that can be removed while keeping the same visual evidence.";
      }
      if (issueType === "table_padding") {
        return "This table appears to use more internal cell padding or gutter spacing than needed, which increases page usage without adding information.";
      }
      if (issueType === "repeated_definitions") {
        return "This term appears to be defined more than once across the document.";
      }
      if (issueType === "flow_breaks") {
        return "This section appears to interrupt the logical sequence of the document.";
      }
      if (issueType === "passive_voice_overuse") {
        return "This sentence uses passive voice and may be shorter and clearer in active form.";
      }
      return issue.signal || "This item was flagged for optimization review.";
    }

    function cleanText(value) {
      return cleanDisplayOcrNoise(value).replace(/\s+/g, " ").trim();
    }

    function normalizeLanguageIssueEvidence(issue, issueType) {
      if (!["verbosity_wordiness", "over_explanation", "low_information_density"].includes(issueType)) {
        return issue;
      }
      const originalText = cleanText(issue?.original_text || "");
      const splitPoints = splitLetteredEvidencePoints(originalText);
      if (splitPoints.length < 2) {
        return issue;
      }
      const longPoints = splitPoints.filter((point) => countWords(point) >= 35);
      if (!longPoints.length) {
        return null;
      }
      const correctedText = longPoints[0];
      if (correctedText === originalText) {
        return issue;
      }
      return {
        ...issue,
        original_text: correctedText,
        evidence_text: correctedText,
        verbose_sentence: correctedText,
        word_count: countWords(correctedText),
        verbose_source_kind: "single_lettered_or_numbered_point",
      };
    }

    function splitLetteredEvidencePoints(value) {
      const text = cleanText(value);
      if (!text) return [];
      const markerRegex = /(^|\s)(?:[a-z]|\d+)[.)]\s+(?=[A-Z])/g;
      const matches = Array.from(text.matchAll(markerRegex));
      if (matches.length < 2) return [text];
      const points = [];
      matches.forEach((match, index) => {
        const markerStart = Number(match.index || 0);
        const start = markerStart + match[0].length;
        const end = index + 1 < matches.length ? Number(matches[index + 1].index || text.length) : text.length;
        const point = text.slice(start, end).replace(/^[\s;:-]+|[\s;:-]+$/g, "").trim();
        if (point) points.push(point);
      });
      return points.length ? points : [text];
    }

    function countWords(value) {
      return (String(value || "").match(/\b\w+\b/g) || []).length;
    }

    function cleanDisplayOcrNoise(value) {
      return String(value || "")
        .replace(/\b(?:etad|tropxe|lbb|ytilauq|ujarantar|dengis|yllacinortcele|neeb|sah|tnemucod)\b/gi, " ")
        .replace(/\(\s*\)/g, " ")
        .replace(/\[\s*\]/g, " ")
        .replace(/\s+([,.;:])/g, "$1")
        .replace(/\(\s+/g, "(")
        .replace(/\s+\)/g, ")")
        .replace(/\s{2,}/g, " ")
        .trim();
    }

    function makeActiveDraft(value) {
      const text = cleanText(value)
        .replace(/^it shall be ensured that\s+/i, "")
        .replace(/^it is responsibility of\s+/i, "")
        .replace(/\bshall be\b/gi, "must be")
        .replace(/\bin order to\b/gi, "to");
      if (!text) return "State the responsible person and the required action directly.";
      return text.length > 170 ? `${text.slice(0, 167)}...` : text;
    }

    function rewriteVerboseSentence(value) {
      const structuredRewrite = rewriteStructuredFieldSentence(value);
      if (structuredRewrite) {
        return structuredRewrite;
      }

      const text = makeActiveDraft(value)
        .replace(/\s+and\s+that\s+/gi, " and ")
        .replace(/\s+for the purpose of\s+/gi, " to ")
        .replace(/\s+due to the fact that\s+/gi, " because ")
        .replace(/\s+at this point in time\s+/gi, " now ")
        .replace(/\s+/g, " ")
        .trim();

      if (/quality control personnel/i.test(text)) {
        return text.replace(/it is responsibility of quality control personnel to ensure that/i, "Quality Control personnel ensure");
      }
      if (/procedure/i.test(text) && /described below/i.test(text)) {
        return "The following sections describe the Quality Control procedures.";
      }
      return text || "Rewrite the sentence with a named owner, a clear action, and fewer words.";
    }

    function rewriteStructuredFieldSentence(value) {
      const text = cleanText(value);
      const fieldMatches = [...text.matchAll(/([A-Za-z][A-Za-z /()_-]{2,40}):\s*([^:]+?)(?=\s+[A-Za-z][A-Za-z /()_-]{2,40}:|$)/g)];
      if (fieldMatches.length < 2) return "";

      const normalized = fieldMatches.slice(0, 5).map(([, label, fieldValue]) => {
        const cleanLabel = cleanText(label).replace(/\s+/g, " ");
        const cleanValue = cleanText(fieldValue).replace(/\s+/g, " ");
        if (!cleanLabel || !cleanValue) return "";
        if (/note/i.test(cleanLabel)) return `Note: ${cleanValue}`;
        return `${cleanLabel}: ${cleanValue}`;
      }).filter(Boolean);

      if (!normalized.length) return "";
      return `Key details: ${normalized.join("; ")}.`;
    }

    function rewritePassiveSentence(value) {
      const text = cleanText(value);
      const ensuredMatch = text.match(/^it shall be ensured that\s+(.+)/i);
      if (ensuredMatch) {
        return `QA ensures that ${ensuredMatch[1]}`;
      }

      const responsibilityMatch = text.match(/^it is responsibility of\s+(.+?)\s+to\s+(.+)/i);
      if (responsibilityMatch) {
        const owner = responsibilityMatch[1].trim();
        const action = responsibilityMatch[2].trim();
        return `${owner} ${action}`;
      }

      const describedMatch = text.match(/^(.+?)\s+(?:are|is)\s+described below\.?$/i);
      if (describedMatch) {
        return `The following sections describe ${describedMatch[1].toLowerCase()}.`;
      }

      return makeActiveDraft(text);
    }

    function buildDuplicateSolution(left, right) {
      const source = cleanText(left);
      const compared = cleanText(right);
      if (!source && !compared) {
        return "Keep one version and remove the repeated text.";
      }
      if (source === compared) {
        return `Exact duplicate detected. Keep one copy only: "${trimEvidence(source)}"`;
      }
      const sourceCore = normalizeForComparison(source);
      const comparedCore = normalizeForComparison(compared);
      if (sourceCore === comparedCore) {
        return `Only numbering or formatting changed. Keep one standard sentence: "${trimEvidence(stripLeadingNumbering(source) || stripLeadingNumbering(compared) || source)}"`;
      }
      const differingWords = summarizeDifferences(source, compared);
      return [
        `Keep one sentence and remove the repeated wording.`,
        differingWords ? `Key difference: ${differingWords}` : "",
        `Preferred sentence: "${trimEvidence(stripLeadingNumbering(source) || source)}"`
      ].filter(Boolean).join("\n");
    }

    function buildStructuredSuggestion(value) {
      const lines = String(value || "").split(/\n+/).map((line) => cleanText(line)).filter(Boolean);
      const labelValueLines = lines.filter((line) => /[:=-]/.test(line));
      if (labelValueLines.length >= 2) {
        const rows = labelValueLines.map((line) => line.replace(/\s*[:=-]\s*/, " | "));
        return {
          title: "Convert this content into a 2-column table.",
          body: `Suggested rows:\n${rows.join("\n")}`
        };
      }
      const fragments = cleanText(value).split(/[.;]/).map((part) => part.trim()).filter(Boolean);
      if (fragments.length >= 2) {
        return {
          title: "Split this paragraph into short bullets.",
          body: `Suggested bullets:\n${fragments.map((part) => `- ${part}`).join("\n")}`
        };
      }
      return {
        title: "Convert this dense text into a clearer structure.",
        body: "Suggested layout: Requirement | Owner | Record / Output"
      };
    }

    function mergeFragmentedSection(value) {
      const parts = String(value || "").split("/").map((part) => cleanText(part)).filter(Boolean);
      if (parts.length >= 2) {
        return `${parts[0]}: ${parts.slice(1).join(" ")}`;
      }
      return "Combine the heading and its short body into the surrounding section so they read as one continuous paragraph.";
    }

    function buildAnnexReference(value) {
      const text = cleanText(value);
      if (!text) return "Refer to the relevant annexure for supporting material.";
      return `Refer to the annexure for the supporting example or template currently written as "${trimEvidence(text)}".`;
    }

    function formattingSuggestion(value) {
      const text = cleanText(value);
      if (!text) {
        return "Remove the extra break or merge the short paragraphs into a single compact block.";
      }
      if (text.includes("[Manual page break]")) {
        return "Remove the manual page break unless the final publication format requires a forced new page.";
      }
      if (text.includes("/")) {
        return "Merge these short one-line paragraphs into one sentence or convert them into a compact bulleted list.";
      }
      return "Remove unnecessary paragraph breaks and keep related content together in one block.";
    }

    function describeRewrite(before, after) {
      const beforeText = cleanText(before);
      const afterText = cleanText(after);
      if (!beforeText || !afterText) {
        return "Converted the sentence into a shorter, more direct instruction.";
      }
      const beforeWords = beforeText.split(/\s+/).length;
      const afterWords = afterText.split(/\s+/).length;
      const reduction = Math.max(0, beforeWords - afterWords);
      if (reduction > 0) {
        return `Reduced the sentence by ${reduction} word${reduction === 1 ? "" : "s"} and made the owner/action clearer.`;
      }
      return "Changed the sentence to direct active wording with a clearer owner and action.";
    }

    function summarizeDifferences(left, right) {
      const leftTokens = new Set(normalizeForComparison(left).split(" ").filter(Boolean));
      const rightTokens = new Set(normalizeForComparison(right).split(" ").filter(Boolean));
      const leftOnly = [...leftTokens].filter((token) => !rightTokens.has(token)).slice(0, 3);
      const rightOnly = [...rightTokens].filter((token) => !leftTokens.has(token)).slice(0, 3);
      const parts = [];
      if (leftOnly.length) parts.push(`only in sentence A: ${leftOnly.join(", ")}`);
      if (rightOnly.length) parts.push(`only in sentence B: ${rightOnly.join(", ")}`);
      return parts.join("; ");
    }

    function stripLeadingNumbering(value) {
      return String(value || "").replace(/^\s*(\d+(?:\.\d+)*|[A-Za-z]\)|[ivxlcdm]+\.)\s+/i, "").trim();
    }

    function normalizeForComparison(value) {
      return stripLeadingNumbering(value)
        .toLowerCase()
        .replace(/[^a-z0-9\s]/g, " ")
        .replace(/\s+/g, " ")
        .trim();
    }

    function updateUploadProgress(percent, state) {
      uploadProgress.hidden = true;
      uploadFill.style.width = `${Math.max(0, Math.min(100, percent))}%`;
      uploadPercent.textContent = `${Math.max(0, Math.min(100, percent))}%`;
      uploadState.textContent = state;
    }

    async function fetchLlmDefaultConfig() {
      try {
        const capabilitiesResponse = await fetch(optimizerApiPath("/llm/capabilities"));
        const capabilitiesData = await capabilitiesResponse.json();
        if (capabilitiesResponse.ok) {
          llmSupportedIssueTypes = Array.isArray(capabilitiesData.supported_issue_types)
            ? capabilitiesData.supported_issue_types
            : [];
        }

        const response = await fetch(optimizerApiPath("/llm/default-config"));
        const data = await response.json();
        if (!response.ok) throw new Error("Unable to load server LLM defaults.");
        serverLlmDefaults = data;
      } catch (error) {
        serverLlmDefaults = null;
      }
    }

    function hasUsableLlmConfig() {
      return Boolean(serverLlmDefaults?.api_key_configured || serverLlmDefaults?.configured);
    }

    async function ensureLlmDefaultsLoaded() {
      if (serverLlmDefaults !== null) {
        return serverLlmDefaults;
      }
      await fetchLlmDefaultConfig();
      return serverLlmDefaults;
    }

    function currentLlmConfig() {
      // Credentials are resolved server-side; never send API keys from the browser.
      return {
        api_base_url: serverLlmDefaults?.api_base_url || "",
        model: serverLlmDefaults?.model || "",
        temperature: serverLlmDefaults?.temperature ?? 0.2,
      };
    }

    function bindApplyControls() {
      document.getElementById("applySelectedBtn")?.addEventListener("click", () => openInteractiveRewriteWorkspace());
      document.getElementById("downloadSelectedReportBtn")?.addEventListener("click", () => downloadSelectedReport());
      document.getElementById("downloadFullReportBtn")?.addEventListener("click", () => downloadFullReport());
      document.getElementById("selectVisibleIssuesBtn")?.addEventListener("click", () => {
        flattenIssues(latestData?.issues || [])
          .filter(matchesIssueFilters)
          .filter(isSelectableOptimizationIssue)
          .forEach((issue) => selectedIssueIds.add(issue.id));
        renderIssuesTable();
        updateSelectedIssueControls();
      });
      document.getElementById("clearSelectedIssuesBtn")?.addEventListener("click", () => {
        selectedIssueIds = new Set();
        renderIssuesTable();
        updateSelectedIssueControls();
      });
      updateSelectedIssueControls();
    }

    function updateSelectedIssueControls() {
      const count = selectedIssueIds.size;
      const status = document.getElementById("selectedIssueCount");
      const applyButton = document.getElementById("applySelectedBtn");
      const selectedReportButton = document.getElementById("downloadSelectedReportBtn");
      const fullReportButton = document.getElementById("downloadFullReportBtn");
      if (status) status.textContent = `${count} selected`;
      if (applyButton) applyButton.disabled = count === 0 || !latestData?.run_id;
      if (selectedReportButton) selectedReportButton.disabled = count === 0 || !latestData?.run_id;
      if (fullReportButton) fullReportButton.disabled = !latestData?.run_id;
    }

    function isLlmRewriteIssue(issue) {
      return LLM_REWRITE_ISSUE_TYPES.has(issue?.issue_type || "");
    }

    function isSelectableOptimizationIssue(issue) {
      return SELECTABLE_OPTIMIZATION_ISSUE_TYPES.has(issue?.issue_type || "");
    }

    async function openInteractiveRewriteWorkspace() {
      if (!latestData?.run_id) return;
      const selectedIssues = flattenIssues(latestData.issues || [])
        .filter((issue) => selectedIssueIds.has(issue.id))
        .filter(isSelectableOptimizationIssue)
        .map((issue) => llmIssuePayload(issue));
      if (!selectedIssues.length) return;

      const workspaceButton = document.getElementById("applySelectedBtn");
      const originalText = workspaceButton?.textContent || "Open Interactive Rewrite Workspace";
      if (workspaceButton) {
        workspaceButton.disabled = true;
        workspaceButton.textContent = "Opening workspace…";
      }

      try {
        const response = await fetch(optimizerApiPath("/rewrite/session/start"), {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            run_id: latestData.run_id,
            selected_issues: selectedIssues,
          }),
        });
        const responseText = await response.text();
        let data = {};
        if (responseText) {
          try {
            data = JSON.parse(responseText);
          } catch {
            data = { detail: responseText };
          }
        }
        if (!response.ok) {
          const detail = typeof data.detail === "string" ? data.detail : JSON.stringify(data.detail || data);
          throw new Error(detail || "Could not start rewrite workspace.");
        }
        const theme = document.documentElement.dataset.theme || "light";
        const embedded = embeddedMode ? "&embedded=1" : "";
        window.location.href = `${OPTIMIZER_API_BASE}/static/rewrite_workspace.html?session_id=${encodeURIComponent(data.session_id)}&theme=${encodeURIComponent(theme)}${embedded}`;
      } catch (error) {
        downloadsBox.insertAdjacentHTML(
          "afterbegin",
          `<span class="apply-status error">Rewrite workspace failed: ${escapeHtml(String(error?.message || "Unknown error"))}</span>`
        );
      } finally {
        if (workspaceButton) {
          workspaceButton.textContent = originalText;
          updateSelectedIssueControls();
        }
      }
    }

    async function downloadSelectedReport() {
      if (!latestData?.run_id) return;
      const selectedIssues = flattenIssues(latestData.issues || [])
        .filter((issue) => selectedIssueIds.has(issue.id))
        .map((issue) => llmIssuePayload(issue));
      if (!selectedIssues.length) return;

      const button = document.getElementById("downloadSelectedReportBtn");
      const originalText = button?.textContent || "Selected report";
      await downloadReportHtml(selectedIssues, button, originalText, `selected-report-${latestData.run_id}.html`);
    }

    async function downloadFullReport() {
      if (!latestData?.run_id) return;
      const reportIssues = flattenIssues(latestData.issues || []).map((issue) => llmIssuePayload(issue));
      if (!reportIssues.length) return;

      const button = document.getElementById("downloadFullReportBtn");
      const originalText = button?.textContent || "Full report";
      await downloadReportHtml(reportIssues, button, originalText, `report-${latestData.run_id}.html`);
    }

    async function downloadReportHtml(reportIssues, button, originalText, filename) {
      if (button) {
        button.disabled = true;
        button.textContent = "Preparing report...";
      }

      try {
        const response = await fetch(optimizerApiPath(`/report/${latestData.run_id}/selected/html`), {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            selected_issues: reportIssues,
            metadata: {
              filename: latestData.filename || getSelectedDocument()?.name || "Document",
              page_count: latestData.page_count || 0,
              paragraph_count: latestData.paragraph_count || 0,
              total_lines: latestData.summary_metrics?.total_lines || latestData.total_lines || 0,
            },
          }),
        });
        const responseText = await response.text();
        if (!response.ok) {
          let detail = responseText;
          try {
            const parsed = JSON.parse(responseText);
            detail = typeof parsed.detail === "string" ? parsed.detail : JSON.stringify(parsed.detail || parsed);
          } catch {
            // Keep plain response text.
          }
          throw new Error(detail || "Could not generate selected report.");
        }
        const blob = new Blob([responseText], { type: "text/html;charset=utf-8" });
        const url = URL.createObjectURL(blob);
        const link = document.createElement("a");
        link.href = url;
        link.download = filename;
        document.body.appendChild(link);
        link.click();
        link.remove();
        URL.revokeObjectURL(url);
        downloadsBox.insertAdjacentHTML(
          "beforeend",
          `<span class="apply-status">Downloaded report with ${reportIssues.length} issue${reportIssues.length === 1 ? "" : "s"}.</span>`
        );
      } catch (error) {
        downloadsBox.insertAdjacentHTML(
          "afterbegin",
          `<span class="apply-status error">Report failed: ${escapeHtml(String(error?.message || "Could not generate report."))}</span>`
        );
      } finally {
        if (button) {
          button.textContent = originalText;
          button.disabled = false;
          updateSelectedIssueControls();
        }
      }
    }

    async function showRewritePreview(data) {
      if (!rewritePreview || !rewritePreviewBody || !rewritePreviewActions) return;
      const previewUrl = optimizerAssetPath(data.preview_url || "");
      const downloadUrl = optimizerAssetPath(data.download_url || "");
      rewritePreview.classList.remove("is-hidden");
      rewritePreviewBody.innerHTML = '<div class="preview-loading">Loading improved document preview...</div>';
      rewritePreviewActions.innerHTML = "";
      try {
        const response = await fetch(previewUrl);
        const responseText = await response.text();
        let preview = {};
        if (responseText) {
          try {
            preview = JSON.parse(responseText);
          } catch {
            preview = { detail: responseText };
          }
        }
        if (!response.ok) {
          throw new Error(preview.detail || "Could not load improved document preview.");
        }
        rewritePreviewBody.innerHTML = renderRewritePreviewBlocks(preview.blocks || []);
        rewritePreviewActions.innerHTML = `
          <span class="apply-status">Verify the preview, then download the improved DOCX.</span>
          <a class="export optimized-download" href="${escapeHtml(downloadUrl)}">Verified - Download DOCX</a>
        `;
        rewritePreview.scrollIntoView({ behavior: "smooth", block: "start" });
      } catch (error) {
        rewritePreviewBody.innerHTML = `<div class="apply-status error">Preview failed: ${escapeHtml(String(error?.message || "Could not load preview."))}</div>`;
        rewritePreviewActions.innerHTML = `<a class="export optimized-download" href="${escapeHtml(downloadUrl)}">Download improved DOCX</a>`;
      }
    }

    function renderRewritePreviewBlocks(blocks) {
      if (!Array.isArray(blocks) || !blocks.length) {
        return '<div class="empty">The improved document has no previewable text.</div>';
      }
      return blocks.map((block) => {
        if (block?.type === "table" && Array.isArray(block.rows)) {
          return `
            <div class="preview-table-wrap">
              <table class="preview-table">
                <tbody>
                  ${block.rows.map((row) => `<tr>${(row || []).map((cell) => `<td>${escapeHtml(cell || "")}</td>`).join("")}</tr>`).join("")}
                </tbody>
              </table>
            </div>
          `;
        }
        const tag = block?.type === "heading" ? "h4" : "p";
        return `<${tag}>${escapeHtml(block?.text || "")}</${tag}>`;
      }).join("");
    }

    function hideRewritePreview() {
      rewritePreview?.classList.add("is-hidden");
    }

    async function requestLlmReview(issueId, button) {
      const issue = flattenIssues(latestData?.issues || []).find((candidate) => candidate.id === issueId);
      const resultPanel = document.getElementById(`llm-result-${issueId}`);
      if (!issue || !resultPanel) return;
      await ensureLlmDefaultsLoaded();
      if (!hasUsableLlmConfig()) {
        resultPanel.hidden = false;
        resultPanel.innerHTML =
          '<h5>LLM solution</h5><div class="llm-result-text">LLM is not configured. A super admin must set up LLM configuration in Settings before using rewrite recommendations.</div>';
        button.disabled = false;
        button.textContent = "LLM Rewrite";
        return;
      }
      if (llmSupportedIssueTypes.length && !llmSupportedIssueTypes.includes(issue.issue_type || "")) {
        resultPanel.hidden = false;
        resultPanel.innerHTML = '<h5>LLM solution</h5><div class="llm-result-text">This issue type is not enabled for LLM review.</div>';
        return;
      }

      button.disabled = true;
      button.textContent = "Rewriting...";
      resultPanel.hidden = false;
      resultPanel.innerHTML = '<h5>LLM solution</h5><div class="llm-result-text">Calling configured LLM endpoint...</div>';

      try {
        const response = await fetch(optimizerApiPath("/llm/review"), {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            issue: llmIssuePayload(issue),
            llm_config: currentLlmConfig(),
          }),
        });
        const responseText = await response.text();
        let data = {};
        if (responseText) {
          try {
            data = JSON.parse(responseText);
          } catch (parseError) {
            data = { detail: responseText };
          }
        }
        if (!response.ok) throw new Error(data.detail || "LLM review failed.");
        const storedReview = normalizedLlmReviewForIssue(data, issue);
        llmReviewsByIssueKey.set(issueStableKey(issue), storedReview);
        if (issue.issue) {
          issue.issue.llm_review = storedReview;
          issue.issue.auto_llm_review = storedReview;
          issue.issue.rewritten_text = coerceLlmTextField(storedReview.final_solution || storedReview.rewritten_text || "");
        }
        issue.llmReview = storedReview;
        resultPanel.innerHTML = renderLlmReviewResult(storedReview, issue);
      } catch (error) {
        const message = String(error?.message || "LLM review failed.");
        const friendly = message === "Not Found"
          ? "LLM backend route not found. Restart the app server to load the latest LLM endpoints."
          : message.includes("403")
          ? "API authentication failed (403). Check your API key, base URL, and model name. Error: " + message
          : message.includes("404")
          ? "LLM provider endpoint not found (404). If you are using Azure OpenAI, enter the full deployment URL including `openai/deployments/...` and `api-version`."
          : message.includes("error code: 1010")
          ? "LLM provider error 1010. This usually means: invalid API key, model not found, or insufficient permissions. Check your LLM provider settings."
          : message;
        resultPanel.innerHTML = `<h5>LLM solution</h5><div class="llm-result-text">${escapeHtml(friendly)}</div>`;
        console.error("LLM Review Error:", error);
      } finally {
        button.disabled = false;
        button.textContent = "LLM Rewrite";
      }
    }

    function llmIssuePayload(issue) {
      const cachedReview = llmReviewsByIssueKey.get(issueStableKey(issue)) || issue.issue?.llm_review || issue.issue?.auto_llm_review || issue.llmReview || null;
      const cachedRewrite = coerceLlmTextField(cachedReview?.final_solution || cachedReview?.rewritten_text || "");
      const source = issue.issue || {};
      return {
        ...source,
        id: issue.id,
        issue_id: issue.id,
        issue_type: issue.issue_type,
        category_title: issue.category,
        category_description: issue.subcategory,
        severity: issue.severity,
        techniques: issue.techniques,
        detection_steps: issue.steps,
        llm_assisted: issue.llmAssisted,
        recommended_action: issue.recommendation || issue.actionRaw,
        reference_example: issue.referenceExample || "",
        original_text: issue.evidence || source.original_text || "",
        section_context: source.section_context || null,
        duplicate_of: source.duplicate_of || null,
        llm_review: cachedReview,
        auto_llm_review: cachedReview,
        rewritten_text: source.rewritten_text || cachedRewrite,
        // Preserve image optimization fields for interactive rewrite.
        image_issue_kind: source.image_issue_kind || issue.image_issue_kind || "",
        image_issue_kind_label: source.image_issue_kind_label || "",
        evidence_images: Array.isArray(source.evidence_images) ? source.evidence_images : [],
        solution_images: Array.isArray(source.solution_images) ? source.solution_images : [],
        source_image_positions: Array.isArray(source.source_image_positions) ? source.source_image_positions : [],
        page_number: source.page_number || issue.location?.page_number || null,
        paragraph_number: source.paragraph_number || issue.location?.paragraph_number || null,
        removed_fraction: source.removed_fraction,
        confidence_score: source.confidence_score,
      };
    }

    function issueStableKey(issue) {
      const source = issue.issue || issue || {};
      const type = issue.issue_type || source.issue_type || "";
      const page = source.page_number || issue.location?.page_number || "";
      const line = source.line_number || issue.location?.line_number || "";
      const endLine = source.line_end_number || issue.location?.line_end_number || line;
      const paragraph = source.paragraph_number || issue.location?.paragraph_number || "";
      const evidence = String(issue.evidence || source.original_text || "").replace(/\s+/g, " ").trim().toLowerCase().slice(0, 180);
      return [latestData?.run_id || "", type, page, line, endLine, paragraph, evidence].join("|");
    }

    function normalizedLlmReviewForIssue(review, issue = null) {
      const normalized = { ...(review || {}) };
      if ((issue?.issue_type || normalized.issue_type || "") === "merge_content") {
        normalized.final_solution = normalizeMergeContentSolution(coerceLlmTextField(normalized.final_solution), issue);
        normalized.metric_cards = metricCardsWithDisplayWordReduction(normalized.metric_cards, issue, normalized.final_solution);
      }
      return normalized;
    }

    function renderLlmReviewResult(review, issue = null) {
      const displayReview = normalizedLlmReviewForIssue(review, issue);
      const schema = llmSchemaForIssueType(review.issue_type || "");
      const sections = ['<h5>LLM solution</h5>'];
      const metricCards = Array.isArray(displayReview.metric_cards) ? displayReview.metric_cards : [];
      if (metricCards.length) {
        sections.push(`
          <div class="llm-metrics-grid">
            ${metricCards.map((card) => `
              <div class="llm-metric-card">
                <div class="llm-metric-label">${escapeHtml(String(card.label || ""))}</div>
                <div class="llm-metric-value">${escapeHtml(String(card.value || ""))}</div>
              </div>
            `).join("")}
          </div>
        `);
      }
      for (const item of schema) {
        const value = String(displayReview[item.key] || "").trim();
        if (!value) continue;
        sections.push(`<h5>${escapeHtml(item.label)}</h5><div class="llm-result-text">${escapeHtml(value)}</div>`);
      }
      return sections.join("");
    }

    function normalizeMergeContentSolution(value, issue = null) {
      const sourceFragments = mergeContentFragments(issue?.evidence || issue?.issue?.original_text || "");
      const text = String(value || "").trim();
      if (!text) return sourceFragments.length > 1 ? mergeContentFragmentsToSinglePoint(sourceFragments) : text;
      if (sourceFragments.length > 1 && mergeContentOutputIsNotSingleCompletePoint(text, sourceFragments)) {
        return mergeContentFragmentsToSinglePoint(sourceFragments);
      }
      const fragments = mergeContentFragments(text);
      if (fragments.length <= 1) {
        const normalizedText = text.replace(/\s+/g, " ").trim();
        if (sourceFragments.length > 1 && mergeSolutionDropsSourcePoints(normalizedText, sourceFragments)) {
          return mergeContentFragmentsToSinglePoint(sourceFragments);
        }
        return normalizedText;
      }

      return mergeContentFragmentsToSinglePoint(fragments);
    }

    function coerceLlmTextField(value) {
      if (typeof value === "string") return value.trim();
      if (Array.isArray(value)) return value.map(coerceLlmTextField).filter(Boolean).join("\n").trim();
      if (value && typeof value === "object") {
        for (const key of ["text", "content", "value", "final_solution", "rewritten_text"]) {
          if (value[key]) return coerceLlmTextField(value[key]);
        }
        return JSON.stringify(value);
      }
      return String(value || "").trim();
    }

    function mergeContentOutputIsNotSingleCompletePoint(text, sourceFragments) {
      const normalized = String(text || "").trim();
      if (!normalized) return true;
      if (mergeSolutionDropsSourcePoints(normalized, sourceFragments)) return true;
      if (mergeContentFragments(normalized).length > 1) return true;
      if (/(?:^|\s)(?:first|second|third|fourth|fifth|next|finally)\s*[,:\-]/i.test(normalized)) return true;
      return false;
    }

    function mergeContentFragmentsToSinglePoint(fragments) {
      let retainedNumber = "";
      const cleaned = fragments.map((fragment) => {
        let stripped = stripMergeContentMarker(fragment);
        const numberMatch = stripped.match(/^(\d+(?:\.\d+)+)\s+(.+)$/);
        if (numberMatch) {
          if (!retainedNumber) retainedNumber = numberMatch[1];
          stripped = numberMatch[2].trim();
        }
        return stripped.replace(/[.;,\s]+$/g, "").trim();
      }).filter(Boolean);

      if (!cleaned.length) return "";
      let merged = joinMergeContentFragments(cleaned);
      if (retainedNumber) merged = `${retainedNumber} ${merged}`;
      return merged.replace(/\s+/g, " ").trim();
    }

    function mergeSolutionDropsSourcePoints(solution, sourceFragments) {
      const solutionTokens = new Set(meaningfulMergeTokens(solution));
      if (!solutionTokens.size) return true;
      let expected = 0;
      let covered = 0;
      for (const sourceFragment of sourceFragments) {
        const sourceTokens = meaningfulMergeTokens(stripMergeContentMarker(sourceFragment));
        if (!sourceTokens.length) continue;
        expected += 1;
        const overlap = sourceTokens.filter((token) => solutionTokens.has(token)).length;
        if (overlap >= Math.max(1, Math.min(2, sourceTokens.length))) covered += 1;
      }
      return expected > 0 && covered < expected;
    }

    function meaningfulMergeTokens(value) {
      const stopwords = new Set(["a", "an", "and", "as", "be", "by", "for", "in", "into", "is", "it", "of", "on", "or", "shall", "the", "then", "to", "with"]);
      const matches = String(value || "").match(/[A-Za-z0-9']+/g) || [];
      return matches.map((token) => token.toLowerCase()).filter((token) => token.length > 2 && !stopwords.has(token));
    }

    function mergeContentFragments(text, options = {}) {
      const cleanedText = options.trimMixedHeading === false ? String(text || "").trim() : trimMixedPointSectionHeading(text);
      const lines = String(cleanedText || "").split(/\r?\n/).map((line) => line.trim()).filter(Boolean);
      if (lines.length > 1) return lines;
      const singleLine = lines[0] || String(cleanedText || "").trim();
      return splitInlineMergePoints(singleLine);
    }

    function trimMixedPointSectionHeading(value) {
      const text = String(value || "").trim();
      if (!text) return "";
      const hasRomanPoints = /(^|\s)(?:i|ii|iii|iv|v|vi|vii|viii|ix|x)\.\s+/g.test(text);
      const hasLetteredPoints = /(^|\s)[a-z]\.\s+(?=[A-Z])/g.test(text);
      if (!hasRomanPoints && !hasLetteredPoints) return text;
      const sectionMatch = text.match(/(^|\s)\d+(?:\.\d+){1,5}\.?\s+[A-Z]/);
      if (!sectionMatch || sectionMatch.index == null) return text;
      return text.slice(0, sectionMatch.index).replace(/[\s;]+$/g, "").trim() || text;
    }

    function splitInlineMergePoints(text) {
      const patterns = [
        /\b\d+(?:\.\d+)+\s+/g,
        /(?:^|\s)(?:\d+[\.)]|[A-Za-z][\.)])\s+/g,
        /(?:^|\s)(?:step|point)\s+\d+\s*[:.)-]\s+/gi,
        /(?:^|\s)Sentence\s+[A-Z]\s+Rewrite\s*:\s*/gi,
        /(?:^|\s)(?:first|second|third|fourth|fifth|next|finally)\s*[,:\-]\s+/gi,
      ];
      for (const pattern of patterns) {
        const matches = [...String(text || "").matchAll(pattern)];
        if (matches.length <= 1) continue;
        return matches.map((match, index) => {
          let start = match.index || 0;
          if (String(text).slice(start, start + 1).match(/\s/)) start += 1;
          const end = index + 1 < matches.length ? matches[index + 1].index || text.length : text.length;
          return String(text).slice(start, end).trim();
        }).filter(Boolean);
      }
      return [String(text || "").trim()].filter(Boolean);
    }

    function formatMergeEvidenceForDisplay(value) {
      const normalized = String(value || "").replace(/\s+/g, " ").trim();
      if (!normalized) return "";
      const markerRegex = /(^|\s)((?:i|ii|iii|iv|v|vi|vii|viii|ix|x|[a-z]|\d+)[.)])\s+(?=[A-Z0-9"'])/gi;
      const matches = [...normalized.matchAll(markerRegex)];
      if (matches.length <= 1) return normalized;
      return matches.map((match, index) => {
        const markerStart = Number(match.index || 0) + String(match[1] || "").length;
        const next = matches[index + 1];
        const end = next ? Number(next.index || normalized.length) : normalized.length;
        return normalized.slice(markerStart, end).trim();
      }).filter(Boolean).join("\n");
    }

    function stripMergeContentMarker(value) {
      return String(value || "")
        .trim()
        .replace(/^Sentence\s+[A-Z]\s+Rewrite\s*:\s*/i, "")
        .replace(/^(?:step|point)\s+\d+\s*[:.)-]\s+/i, "")
        .replace(/^(?:[-*•]+|\(?[A-Za-z0-9]+\)|[A-Za-z0-9]+[.)])\s+/, "")
        .trim();
    }

    function joinMergeContentFragments(fragments) {
      const cleaned = fragments.map((fragment) => String(fragment || "").replace(/[.;\s]+$/g, "").trim()).filter(Boolean);
      if (cleaned.length <= 1) return cleaned.length ? `${cleaned[0]}.` : "";
      const continuation = cleaned.slice(1).map(lowercaseInitialForContinuation);
      if (cleaned.length === 2) return `${cleaned[0]}, and ${continuation[0]}.`;
      return `${[cleaned[0], ...continuation.slice(0, -1)].join("; ")}; and ${continuation[continuation.length - 1]}.`;
    }

    function lowercaseInitialForContinuation(value) {
      const text = String(value || "").trim();
      if (text.length < 2 || !/[A-Z]/.test(text[0]) || !/[a-z]/.test(text[1])) return text;
      return text[0].toLowerCase() + text.slice(1);
    }

    function metricCardsWithDisplayWordReduction(cards, issue, finalSolution) {
      const nextCards = Array.isArray(cards) ? cards.map((card) => ({ ...card })) : [];
      const sourceText = issue?.evidence || issue?.issue?.original_text || "";
      const originalWords = countWords(sourceText);
      const solutionWords = countWords(finalSolution || "");
      if (!originalWords || !solutionWords) return nextCards;
      const reduction = Math.max(0, Math.min(100, Math.round(((originalWords - solutionWords) / originalWords) * 100)));
      const existing = nextCards.find((card) => String(card.label || "").toLowerCase() === "word reduction");
      if (existing) {
        existing.value = `${reduction}%`;
      } else {
        nextCards.push({ label: "Word Reduction", value: `${reduction}%` });
      }
      const originalLines = countNonEmptyLines(sourceText);
      const solutionLines = countNonEmptyLines(finalSolution || "");
      if (originalLines && solutionLines) {
        const lineReduction = Math.max(0, Math.min(100, Math.round(((originalLines - solutionLines) / originalLines) * 100)));
        const lineCard = nextCards.find((card) => String(card.label || "").toLowerCase() === "line reduction");
        if (lineCard) {
          lineCard.value = `${lineReduction}%`;
        } else {
          nextCards.push({ label: "Line Reduction", value: `${lineReduction}%` });
        }
      }
      return nextCards;
    }

    function countWords(value) {
      const matches = String(value || "").match(/\b[\w']+\b/g);
      return matches ? matches.length : 0;
    }

    function countNonEmptyLines(value) {
      const lines = String(value || "").split(/\r?\n/).map((line) => line.trim()).filter(Boolean);
      return lines.length || (String(value || "").trim() ? 1 : 0);
    }

    function llmSchemaForIssueType(issueType) {
      if (issueType === "semantic_redundancy") {
        return [
          { key: "reason", label: "Reason" },
          { key: "final_solution", label: "Separate rewrites" },
        ];
      }
      return [
        { key: "final_solution", label: "Final Solution" },
      ];
    }

    function normalizeSummaryMetrics(metrics, pageCount) {
      const safePageCount = Math.max(0, Number(pageCount || 0));
      const totalPages = Math.max(0, Number(metrics.total_pages || safePageCount));
      const totalLines = Math.max(0, Number(metrics.total_lines || 0));
      const totalIssues = Math.max(0, Number(metrics.total_issues || 0));
      const affectedPages = Math.max(0, Math.min(safePageCount, Number(metrics.affected_pages || 0)));
      const estimatedLineSaving = Math.max(0, Math.min(totalLines, Number(metrics.estimated_line_saving || 0)));
      const estimatedLinesAfterRaw =
        metrics.estimated_total_lines_after_optimization ?? (totalLines - estimatedLineSaving);
      const estimatedTotalLinesAfterOptimization = Math.max(
        0,
        Math.min(totalLines, Number(estimatedLinesAfterRaw || 0)),
      );
      let estimatedPageSaving = Math.max(0, Number(metrics.estimated_page_saving || 0));
      if (safePageCount > 0) {
        estimatedPageSaving = Math.min(estimatedPageSaving, affectedPages, Math.max(safePageCount - 1, 0));
      } else {
        estimatedPageSaving = 0;
      }
      const pagesAfterOptimizing = safePageCount > 0 ? Math.max(1, safePageCount - estimatedPageSaving) : 0;
      const reductionPercent = safePageCount > 0 ? Math.round((estimatedPageSaving / safePageCount) * 100) : 0;
      const overallOptimizationPercentage = totalLines > 0
        ? Number((Number(metrics.overall_optimization_percentage ?? ((estimatedLineSaving / totalLines) * 100)) || 0).toFixed(2))
        : 0;
      return {
        total_pages: totalPages,
        total_lines: totalLines,
        total_issues: totalIssues,
        affected_pages: affectedPages,
        estimated_line_saving: estimatedLineSaving,
        estimated_total_lines_after_optimization: estimatedTotalLinesAfterOptimization,
        estimated_page_saving: estimatedPageSaving,
        pages_after_optimizing: pagesAfterOptimizing,
        estimated_total_pages_after_optimization: Math.max(0, Number(metrics.estimated_total_pages_after_optimization || pagesAfterOptimizing)),
        overall_optimization_percentage: overallOptimizationPercentage,
        reduction_percent: Math.max(0, Math.min(100, reductionPercent)),
      };
    }

    function toggleSummaryDrawer(forceOpen) {
      const shouldOpen = typeof forceOpen === "boolean"
        ? forceOpen
        : !metricsTrack.classList.contains("show-document");
      metricsTrack.classList.toggle("show-document", shouldOpen);
      summaryDrawerToggle.textContent = shouldOpen ? "<" : ">";
      summaryDrawerToggle.setAttribute("aria-expanded", shouldOpen ? "true" : "false");
    }

    function deriveSeverityCounts(issues, fallbackCounts) {
      const derived = {
        very_high: 0,
        high: 0,
        medium_high: 0,
        medium: 0,
        low: 0,
      };
      if (Array.isArray(issues) && issues.length) {
        for (const issue of issues) {
          const severity = effectiveSeverity(issue, normalizeIssueType(issue.issue_type || ""));
          if (severity === "Very High") derived.very_high += 1;
          else if (severity === "High") derived.high += 1;
          else if (severity === "Medium-High") derived.medium_high += 1;
          else if (severity === "Medium") derived.medium += 1;
          else if (severity === "Low") derived.low += 1;
        }
        return derived;
      }
      return {
        very_high: Math.max(0, Number(fallbackCounts.very_high || 0)),
        high: Math.max(0, Number(fallbackCounts.high || 0)),
        medium_high: Math.max(0, Number(fallbackCounts.medium_high || 0)),
        medium: Math.max(0, Number(fallbackCounts.medium || 0)),
        low: Math.max(0, Number(fallbackCounts.low || 0)),
      };
    }

    function resetUploadProgress() {
      uploadProgress.hidden = true;
      uploadFill.style.width = "0%";
      uploadPercent.textContent = "0%";
      uploadState.textContent = "Waiting to analyse";
    }

    function syncDocumentListToggle() {
      const hasDocuments = selectedDocuments.length > 0;
      documentListToggle.classList.toggle("is-hidden", !hasDocuments);
      documentListToggle.textContent = isDocumentListCollapsed ? "v" : "^";
      documentListToggle.setAttribute("aria-expanded", String(!isDocumentListCollapsed));
      documentListToggle.setAttribute("aria-label", isDocumentListCollapsed ? "Expand document list" : "Collapse document list");
    }

    function showResultsShell() {
      metricsSection.classList.remove("is-hidden");
      issueBrowser.classList.remove("is-hidden");
      footerRow.classList.remove("is-hidden");
    }

    function hideResultsShell() {
      toggleSummaryDrawer(false);
      metricsSection.classList.add("is-hidden");
      issueBrowser.classList.add("is-hidden");
      footerRow.classList.add("is-hidden");
    }

    function renderDocumentList() {
      syncDocumentListToggle();
      if (!selectedDocuments.length) {
        documentList.classList.add("is-hidden");
        documentList.classList.remove("is-collapsed");
        documentList.innerHTML = "";
        return;
      }

      documentList.classList.remove("is-hidden");
      documentList.classList.toggle("is-collapsed", isDocumentListCollapsed);
      documentList.innerHTML = selectedDocuments.map((document) => {
        const issueCount = document.data?.issue_count;
        const progressValue = Math.max(0, Math.min(100, Number(document.progress || 0)));
        const isProcessing = document.status === "uploading";
        const itemMeta = document.error
          ? document.error
          : document.data
          ? `${document.data.page_count || 0} pages - ${document.data.paragraph_count || 0} paragraphs`
          : isProcessing
          ? `${formatBytes(document.file.size)} - ${document.phase || "Analysis in progress"}`
          : `${formatBytes(document.file.size)} - not analysed yet`;
        const footerText = issueCount != null
          ? `${issueCount} issues detected`
          : "0 issues detected";
        const details = document.progressDetails || {};
        const liveMeta = details.line || details.detail || document.phase || "Analysis in progress";
        return `
          <button class="document-item ${document.id === selectedDocumentId ? "active" : ""} ${isProcessing ? "is-processing" : ""}" type="button" data-document-id="${escapeHtml(document.id)}">
            <div class="document-item-head">
              <div class="document-item-title-block">
                <div class="document-item-title">${escapeHtml(document.file.name)}</div>
              </div>
              ${isProcessing
                ? `<span class="document-progress-ring" style="--progress: ${progressValue}%;" aria-label="${escapeHtml(`Analysis progress ${progressValue}%`)}">
                    <span class="document-progress-value">${escapeHtml(`${progressValue}%`)}</span>
                  </span>`
                : `<span class="document-state ${escapeHtml(documentStateClass(document.status))}">${escapeHtml(documentStateLabel(document.status))}</span>`}
            </div>
            <div class="document-item-meta">${escapeHtml(isProcessing ? `${formatBytes(document.file.size)} - ${liveMeta}` : itemMeta)}</div>
            <div class="document-item-foot ${isProcessing ? "is-hidden" : ""}">
              <span class="document-item-meta ${issueCount != null ? "" : "document-item-meta-placeholder"}">
                ${escapeHtml(footerText)}
              </span>
            </div>
          </button>
        `;
      }).join("");

      documentList.querySelectorAll("[data-document-id]").forEach((button) => {
        button.addEventListener("click", () => {
          selectedDocumentId = button.getAttribute("data-document-id");
          openIssueId = null;
          renderDocumentList();
          renderSelectedDocument();
        });
      });
    }

    function buildProgressDetails(event, previous = {}) {
      const normalized = normalizeProgressEvent(event);
      return {
        title: normalized.title || previous?.title || "Analysis in progress",
        detail: normalized.detail || previous?.detail || "Analysis in progress",
        line: normalized.line || normalized.detail || normalized.title || previous?.line || "Analysis in progress",
      };
    }

    function normalizeProgressEvent(event) {
      const type = String(event?.type || "");
      const phase = String(event?.phase || "");
      const message = String(event?.message || event?.detail || "").trim();
      const progress = typeof event?.progress === "number" ? Math.round(event.progress) : null;
      const phaseKey = phase.toLowerCase();

      if (type === "result") {
        const issueCount = event?.data?.issue_count ?? 0;
        const pageCount = event?.data?.page_count ?? 0;
        const detail = `Report ready with ${issueCount} issue${Number(issueCount) === 1 ? "" : "s"} across ${pageCount} page${Number(pageCount) === 1 ? "" : "s"}.`;
        return {
          title: "Analysis complete",
          detail,
          line: "Analysis complete",
        };
      }

      if (type === "error") {
        return {
          title: "Analysis failed",
          detail: message || "The optimizer could not complete this document.",
          line: message || "Analysis failed",
        };
      }

      if (phaseKey.includes("upload")) {
        return {
          title: "Uploading document",
          detail: "Sending the selected file to the optimizer service.",
          line: message || "Uploading document to optimizer",
        };
      }

      if (phaseKey.includes("document_reading") || phaseKey.includes("document_loaded")) {
        const detail = event?.paragraph_count != null
          ? `Text extracted from ${event.paragraph_count} paragraphs`
          : "Extracting text, tables, and layout signals";
        return {
          title: "Extracting document content",
          detail,
          line: message && message !== "Reading document structure" ? message : detail,
        };
      }

      if (phaseKey.includes("content_analysis")) {
        return {
          title: "Analysing document content",
          detail: "Checking extracted text for structure, repetition, and optimization issues",
          line: message || "Checking extracted text for structure, repetition, and optimization issues",
        };
      }

      if (phaseKey.includes("image_crop")) {
        const imagePosition = event?.image_total != null
          ? `image ${event?.image_current || 0} of ${event.image_total}`
          : "image workspace";
        const detail = message || `Checking ${imagePosition} for blank workspace`;
        return {
          title: "Checking image workspace",
          detail,
          line: detail,
        };
      }

      if (phaseKey.includes("image_analysis")) {
        return {
          title: "Analysing images",
          detail: message || "Inspecting image blocks for blank workspace and layout optimization",
          line: message || "Analysing images",
        };
      }

      if (phaseKey.includes("issues_detected")) {
        const detail = event?.issue_count != null
          ? `Detected ${event.issue_count} optimization candidate${Number(event.issue_count) === 1 ? "" : "s"}`
          : "Finding optimization issues";
        return {
          title: "Finding optimization issues",
          detail,
          line: message || detail,
        };
      }

      if (phaseKey.includes("report")) {
        return {
          title: "Generating report",
          detail: "Building checklist, metrics, citations, and report output",
          line: message || "Generating report output",
        };
      }

      return {
        title: message || "Analysis in progress",
        detail: message || "Analysis in progress",
        line: message || "Analysis in progress",
      };
    }

    function renderSelectedDocument() {
      const documentRecord = getSelectedDocument();
      latestData = documentRecord?.data || null;

      if (!documentRecord) {
        downloadsBox.innerHTML = "";
        hideResultsShell();
        syncTopSelectionSummary();
        return;
      }

      if (documentRecord.status === "complete" && documentRecord.data) {
        syncTopSelectionSummary();
        renderDashboard(documentRecord.data, documentRecord);
        return;
      }

      downloadsBox.innerHTML = "";
      hideResultsShell();
      syncTopSelectionSummary();
    }

    function getDocumentById(documentId) {
      return selectedDocuments.find((document) => document.id === documentId) || null;
    }

    function getSelectedDocument() {
      return getDocumentById(selectedDocumentId);
    }

    function updateDocumentState(documentId, updates) {
      selectedDocuments = selectedDocuments.map((document) =>
        document.id === documentId ? { ...document, ...updates } : document
      );
      const selectedDocument = getSelectedDocument();
      if (!selectedDocumentId || (!selectedDocument && selectedDocuments.length)) {
        selectedDocumentId = selectedDocuments[0].id;
      }
      if (!latestData) {
        const firstComplete = selectedDocuments.find((document) => document.status === "complete" && document.data);
        if (firstComplete && !getSelectedDocument()?.data) {
          selectedDocumentId = firstComplete.id;
        }
      }
      updateBatchProgress();
      renderDocumentList();
      if (selectedDocumentId === documentId || !getSelectedDocument()?.data) {
        renderSelectedDocument();
      }
      notifyPortalProgress();
    }

    function updateDocumentProgress(documentId, nextProgress) {
      const documentRecord = getDocumentById(documentId);
      if (!documentRecord) return;
      const safeProgress = Math.max(
        Number(documentRecord.progress || 0),
        Math.max(0, Math.min(100, Number(nextProgress || 0))),
      );
      if (safeProgress === Number(documentRecord.progress || 0)) return;
      updateDocumentState(documentId, { progress: safeProgress });
    }

    function updateBatchProgress() {
      const total = selectedDocuments.length;
      if (!total) {
        resetUploadProgress();
        statusBox.textContent = "";
        return;
      }

      const completeCount = selectedDocuments.filter((document) => document.status === "complete").length;
      const errorCount = selectedDocuments.filter((document) => document.status === "error").length;
      const processingCount = selectedDocuments.filter((document) => document.status === "uploading").length;
      const finishedCount = completeCount + errorCount;
      const percent = total
        ? Math.round(selectedDocuments.reduce((sum, document) => {
          if (document.status === "complete" || document.status === "error") return sum + 100;
          return sum + Math.max(0, Math.min(100, Number(document.progress || 0)));
        }, 0) / total)
        : 0;
      const queuedCount = selectedDocuments.filter((document) => document.status === "queued").length;
      let state = `Processing ${finishedCount} of ${total} documents...`;
      const activeDocument = selectedDocuments.find((document) => document.status === "uploading");
      if (activeDocument) {
        state = buildDocumentProgressLine(activeDocument, true);
      } else if (processingCount) {
        state = `${processingCount} processing, ${queuedCount} queued, ${finishedCount} finished.`;
      } else if (finishedCount === total) {
        state = errorCount ? `Analysis finished with ${errorCount} error${errorCount === 1 ? "" : "s"}.` : "All document analyses complete.";
      }
      statusBox.textContent = state;
      updateUploadProgress(percent, state);
      notifyPortalProgress(percent, activeDocument ? buildDocumentProgressText(activeDocument) : state);
    }

    function notifyPortalProgress(percentOverride, stateOverride) {
      if (!embeddedMode || !window.parent || window.parent === window) return;
      const total = selectedDocuments.length;
      const activeDocument = selectedDocuments.find((document) => document.status === "uploading") || getSelectedDocument();
      const progress = typeof percentOverride === "number"
        ? Math.max(0, Math.min(100, percentOverride))
        : total
        ? Math.round(selectedDocuments.reduce((sum, document) => {
          if (document.status === "complete" || document.status === "error") return sum + 100;
          return sum + Math.max(0, Math.min(100, Number(document.progress || 0)));
        }, 0) / total)
        : 0;
      const phase = stateOverride || buildDocumentProgressText(activeDocument || {}) || documentProgressLabel(activeDocument || {}) || "Analysis in progress";
      window.parent.postMessage(
        {
          source: "gxp-docs-ai-optimizer",
          type: "optimizer-progress",
          progress,
          phase,
          fileName: activeDocument?.file?.name || "",
          total,
          finished: selectedDocuments.filter((document) => document.status === "complete" || document.status === "error").length,
          processing: selectedDocuments.filter((document) => document.status === "uploading").length,
        },
        "*"
      );
    }

    function notifyPortalError(message) {
      if (!embeddedMode || !window.parent || window.parent === window) return;
      window.parent.postMessage(
        {
          source: "gxp-docs-ai-optimizer",
          type: "optimizer-error",
          message: message || "Document analysis could not start.",
        },
        "*"
      );
    }

    function documentProgressLabel(document) {
      if (document.status === "complete") return "Analysis complete";
      if (document.status === "error") return "Analysis failed";
      if (document.status === "uploading") return buildDocumentProgressText(document) || document.phase || "Analysis in progress";
      return "Queued";
    }

    function buildDocumentProgressText(document) {
      if (!document) return "";
      const details = document.progressDetails || {};
      return details.line || details.detail || document.phase || details.title || "";
    }

    function buildDocumentProgressLine(document, includePercent = false) {
      if (!document?.file) return "";
      const progress = Math.max(0, Math.min(100, Math.round(Number(document.progress || 0))));
      const text = buildDocumentProgressText(document) || "Analysis in progress";
      return `${document.file.name} - ${text}${includePercent ? ` (${progress}%)` : ""}`;
    }

    function documentStateLabel(status) {
      if (status === "complete") return "Complete";
      if (status === "error") return "Failed";
      if (status === "uploading") return "In progress";
      return "Queued";
    }

    function documentStateClass(status) {
      if (status === "complete") return "complete";
      if (status === "error") return "error";
      if (status === "uploading") return "processing";
      return "";
    }

    function fileKey(file) {
      return [
        String(file?.name || "").toLowerCase(),
        Number(file?.size || 0),
        Number(file?.lastModified || 0),
      ].join("::");
    }

    function syncInputFiles(files) {
      const transfer = new DataTransfer();
      for (const file of files.slice(0, MAX_DOCUMENTS)) {
        transfer.items.add(file);
      }
      fileInput.files = transfer.files;
    }

    function formatBytes(bytes) {
      const value = Number(bytes || 0);
      if (value < 1024) return `${value} B`;
      if (value < 1024 * 1024) return `${(value / 1024).toFixed(1)} KB`;
      return `${(value / (1024 * 1024)).toFixed(1)} MB`;
    }

    function trimEvidence(value) {
      const normalized = String(value).replace(/\s+/g, " ").trim();
      return normalized;
    }

    function escapeHtml(value) {
      return String(value || "")
        .replaceAll("&", "&amp;")
        .replaceAll("<", "&lt;")
        .replaceAll(">", "&gt;")
        .replaceAll('"', "&quot;")
        .replaceAll("'", "&#039;");
    }
