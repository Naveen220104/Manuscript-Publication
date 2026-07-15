(() => {
  const OPTIMIZER_API_BASE = (() => {
    const path = String(window.location.pathname || "");
    if (path.startsWith("/api/optimizer")) return "/api/optimizer";
    if (path.startsWith("/optimizer")) return "/optimizer";
    return "";
  })();
  const optimizerApiPath = (path) => `${OPTIMIZER_API_BASE}${path}`;
  const MAX_FILE_SIZE_BYTES = 100 * 1024 * 1024;
  const ALLOWED = new Set([".pdf", ".docx"]);

  const documentInput = document.getElementById("documentInput");
  const templateInput = document.getElementById("templateInput");
  const documentDrop = document.getElementById("documentDrop");
  const templateDrop = document.getElementById("templateDrop");
  const documentName = document.getElementById("documentName");
  const templateName = document.getElementById("templateName");
  const documentSelectBtn = document.getElementById("documentSelectBtn");
  const templateSelectBtn = document.getElementById("templateSelectBtn");
  const openWorkspaceBtn = document.getElementById("openWorkspaceBtn");
  const statusBox = document.getElementById("status");

  let documentFile = null;
  let templateFile = null;
  let busy = false;

  function formatBytes(size) {
    if (size < 1024) return `${size} B`;
    if (size < 1024 * 1024) return `${(size / 1024).toFixed(1)} KB`;
    return `${(size / (1024 * 1024)).toFixed(1)} MB`;
  }

  function setStatus(message, isError = false) {
    statusBox.textContent = message || "";
    statusBox.classList.toggle("is-error", Boolean(isError));
  }

  function extensionOf(file) {
    const name = String(file?.name || "").toLowerCase();
    const idx = name.lastIndexOf(".");
    return idx >= 0 ? name.slice(idx) : "";
  }

  function validateFile(file, label) {
    if (!file) return `${label} is required.`;
    if (!ALLOWED.has(extensionOf(file))) {
      return `${label} must be a .docx or .pdf file.`;
    }
    if (file.size > MAX_FILE_SIZE_BYTES) {
      return `${label} exceeds the 100MB limit.`;
    }
    return "";
  }

  function syncUi() {
    documentName.textContent = documentFile
      ? `${documentFile.name} · ${formatBytes(documentFile.size)}`
      : "Supports .docx and .pdf — max 100MB";
    templateName.textContent = templateFile
      ? `${templateFile.name} · ${formatBytes(templateFile.size)}`
      : "Supports .docx and .pdf — max 100MB";
    documentDrop.classList.toggle("has-file", Boolean(documentFile));
    templateDrop.classList.toggle("has-file", Boolean(templateFile));
    openWorkspaceBtn.disabled = busy || !documentFile || !templateFile;
    openWorkspaceBtn.textContent = busy ? "Opening workspace…" : "Open Interactive Dashboard";
  }

  function assignFile(slot, file) {
    if (!file) return;
    const label = slot === "document" ? "Document" : "Template";
    const error = validateFile(file, label);
    if (error) {
      setStatus(error, true);
      return;
    }
    if (slot === "document") documentFile = file;
    else templateFile = file;
    setStatus("");
    syncUi();
  }

  function wireDropZone(zone, input, slot) {
    zone.addEventListener("dragover", (event) => {
      event.preventDefault();
      zone.classList.add("dragover");
    });
    zone.addEventListener("dragleave", () => zone.classList.remove("dragover"));
    zone.addEventListener("drop", (event) => {
      event.preventDefault();
      zone.classList.remove("dragover");
      const file = event.dataTransfer?.files?.[0];
      assignFile(slot, file);
    });
    input.addEventListener("change", () => {
      const file = input.files?.[0] || null;
      assignFile(slot, file);
      input.value = "";
    });
  }

  documentSelectBtn.addEventListener("click", () => documentInput.click());
  templateSelectBtn.addEventListener("click", () => templateInput.click());
  wireDropZone(documentDrop, documentInput, "document");
  wireDropZone(templateDrop, templateInput, "template");

  openWorkspaceBtn.addEventListener("click", async () => {
    const documentError = validateFile(documentFile, "Document");
    const templateError = validateFile(templateFile, "Template");
    if (documentError || templateError) {
      setStatus(documentError || templateError, true);
      return;
    }

    busy = true;
    syncUi();
    setStatus("Uploading, aligning to template, and building Preview…");

    try {
      const formData = new FormData();
      formData.append("document", documentFile);
      formData.append("template", templateFile);
      const controller = new AbortController();
      // Parse + template align + Preview PDF can take longer on big manuscripts.
      const timeoutMs = 240000;
      const timeoutId = window.setTimeout(() => controller.abort(), timeoutMs);
      let response;
      try {
        response = await fetch(optimizerApiPath("/rewrite/session/start-conversion"), {
          method: "POST",
          body: formData,
          signal: controller.signal,
        });
      } finally {
        window.clearTimeout(timeoutId);
      }
      const payload = await response.json().catch(() => ({}));
      if (!response.ok) {
        const detail =
          typeof payload.detail === "string"
            ? payload.detail
            : JSON.stringify(payload.detail || payload) || "Could not start conversion workspace.";
        throw new Error(detail);
      }
      if (!payload.session_id) {
        throw new Error("Server did not return a workspace session id.");
      }
      setStatus("Opening workspace…");
      const theme = document.documentElement.dataset.theme || "light";
      const embedded = document.documentElement.dataset.embedded === "true" ? "&embedded=1" : "";
      window.location.href = `${OPTIMIZER_API_BASE}/static/rewrite_workspace.html?session_id=${encodeURIComponent(
        payload.session_id
      )}&theme=${encodeURIComponent(theme)}${embedded}`;
    } catch (error) {
      const message =
        error?.name === "AbortError"
          ? "Opening the workspace timed out. Try again, or upload a .docx manuscript."
          : error?.message || "Upload failed.";
      setStatus(message, true);
      busy = false;
      syncUi();
    }
  });

  syncUi();
})();
