/**
 * Tiptap (ProseMirror) section editor for the rewrite workspace middle panel.
 * Content-first AI writing surface — not a Word page renderer.
 */
import { Editor } from "https://esm.sh/@tiptap/core@2.11.5";
import StarterKit from "https://esm.sh/@tiptap/starter-kit@2.11.5";
import Underline from "https://esm.sh/@tiptap/extension-underline@2.11.5";
import Image from "https://esm.sh/@tiptap/extension-image@2.11.5";
import Placeholder from "https://esm.sh/@tiptap/extension-placeholder@2.11.5";
import Table from "https://esm.sh/@tiptap/extension-table@2.11.5";
import TableRow from "https://esm.sh/@tiptap/extension-table-row@2.11.5";
import TableCell from "https://esm.sh/@tiptap/extension-table-cell@2.11.5";
import TableHeader from "https://esm.sh/@tiptap/extension-table-header@2.11.5";
import TaskList from "https://esm.sh/@tiptap/extension-task-list@2.11.5";
import TaskItem from "https://esm.sh/@tiptap/extension-task-item@2.11.5";
import Link from "https://esm.sh/@tiptap/extension-link@2.11.5";

function escapeHtml(value) {
  return String(value || "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function looksLikeListOrOutline(text) {
  const value = String(text || "").replace(/\s+/g, " ").trim();
  if (!value) return false;
  return /^(?:\d+(?:\.\d+){0,4}\.?|[a-z]\.|\([a-z]\)|[ivxlcdm]+\.|\([ivxlcdm]+\)|[-•*])(?:\s+|$)/i.test(
    value
  );
}

function isGenuineTableParagraph(item) {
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
}

function shouldRenderGroupAsTable(group) {
  const members = (group || []).filter(isGenuineTableParagraph);
  if (members.length < 2) return false;
  const cols = new Set(members.map((item) => Number(item.cell_index)));
  const rows = new Set(members.map((item) => Number(item.row_index)));
  if (cols.size < 2) return false;
  if (rows.size < 2 && members.length < 4) return false;
  const listHits = members.filter((item) => looksLikeListOrOutline(item.text)).length;
  if (listHits / members.length >= 0.7 && cols.size <= 2) return false;
  return true;
}

function parseNumberedMarker(text) {
  const match = String(text || "").trim().match(/^\s*(\d+)[.)]\s+([\s\S]*)$/);
  if (!match) return null;
  return { start: Number(match[1]) || 1, body: match[2] };
}

function parseBulletMarker(text) {
  const match = String(text || "").trim().match(/^\s*[-•*]\s+([\s\S]*)$/);
  if (!match) return null;
  return { body: match[1] };
}

/**
 * Convert session paragraph blocks into semantic HTML for TipTap.
 * Consecutive numbered/bullet paragraphs become one list so markers
 * continue (1, 2, 3…) instead of restarting at 1 for every item.
 */
export function blocksToSemanticHtml(blocks, { resolveImageUrl } = {}) {
  const items = Array.isArray(blocks) ? blocks : [];
  if (!items.length) return "<p></p>";

  const parts = [];
  let index = 0;
  let pendingListType = "";
  let pendingListItems = [];
  let pendingListStart = 1;

  const flushList = () => {
    if (!pendingListItems.length) return;
    const tag = pendingListType === "ol" ? "ol" : "ul";
    const startAttr =
      tag === "ol" && pendingListStart > 1 ? ` start="${pendingListStart}"` : "";
    parts.push(
      `<${tag}${startAttr}>${pendingListItems
        .map((item) => {
          const idAttr = item.paragraphId
            ? ` data-paragraph-id="${escapeHtml(item.paragraphId)}"`
            : "";
          return `<li${idAttr}>${item.body}</li>`;
        })
        .join("")}</${tag}>`
    );
    pendingListType = "";
    pendingListItems = [];
    pendingListStart = 1;
  };

  const pushParagraph = (text, paragraphId) => {
    const raw = String(text || "");
    const trimmed = raw.trim();
    const idAttr = paragraphId ? ` data-paragraph-id="${escapeHtml(paragraphId)}"` : "";
    if (!trimmed) {
      // Keep an in-progress list open across blank/empty paragraphs.
      return;
    }
    const bullet = parseBulletMarker(trimmed);
    if (bullet) {
      if (pendingListType && pendingListType !== "ul") flushList();
      pendingListType = "ul";
      pendingListItems.push({
        paragraphId: paragraphId || "",
        body: escapeHtml(bullet.body).replace(/\n/g, "<br>"),
      });
      return;
    }
    const numbered = parseNumberedMarker(trimmed);
    if (numbered) {
      if (pendingListType && pendingListType !== "ol") flushList();
      if (!pendingListItems.length) pendingListStart = numbered.start;
      pendingListType = "ol";
      pendingListItems.push({
        paragraphId: paragraphId || "",
        body: escapeHtml(numbered.body).replace(/\n/g, "<br>"),
      });
      return;
    }
    flushList();
    parts.push(`<p${idAttr}>${escapeHtml(raw).replace(/\n/g, "<br>")}</p>`);
  };

  const pushHeading = (text, paragraphId, headingLevel = 2) => {
    flushList();
    const level = Math.min(3, Math.max(2, Number(headingLevel) || 2));
    const idAttr = paragraphId ? ` data-paragraph-id="${escapeHtml(paragraphId)}"` : "";
    parts.push(`<h${level}${idAttr}>${escapeHtml(String(text || "").trim()) || "Untitled"}</h${level}>`);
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
      group.forEach((item) => pushParagraph(item?.text, item?.paragraph_id));
      return;
    }
    const maxCell = Math.max(
      0,
      ...rowIndexes.map((row) => Math.max(-1, ...Array.from(rowMap.get(row).keys())))
    );
    const rowsHtml = rowIndexes
      .map((row, rowPos) => {
        const cellMap = rowMap.get(row);
        const cells = [];
        for (let cell = 0; cell <= maxCell; cell += 1) {
          const cellItems = cellMap.get(cell) || [];
          const text = cellItems.map((item) => String(item?.text || "").trim()).filter(Boolean).join("\n");
          const tag = rowPos === 0 ? "th" : "td";
          // TipTap table cells require block content (<p>), not bare text.
          const body = escapeHtml(text).replace(/\n/g, "<br>") || "<br>";
          cells.push(`<${tag}><p>${body}</p></${tag}>`);
        }
        return `<tr>${cells.join("")}</tr>`;
      })
      .join("");
    const tableIndexAttr = Number.isFinite(tableIndex) ? ` data-table-index="${tableIndex}"` : "";
    console.info("[editor-table]", {
      sourceElementType: "session_paragraphs",
      detectedType: "table",
      reason: "genuine_multi_cell_geometry",
      tableIndex,
      rows: rowIndexes.length,
      cols: maxCell + 1,
      sample: String(group[0]?.text || "").slice(0, 80),
    });
    parts.push(
      `<table class="section-doc-table word-table"${tableIndexAttr}><tbody>${rowsHtml}</tbody></table>`
    );
  };

  while (index < items.length) {
    const item = items[index];
    const type = String(item?.block_type || "text").toLowerCase();
    if (item?.is_heading) {
      pushHeading(item?.text, item?.paragraph_id, item?.heading_level || 2);
      index += 1;
      continue;
    }
    if (type === "image") {
      flushList();
      const path = String(item?.image_path || "").trim();
      const url =
        typeof resolveImageUrl === "function"
          ? resolveImageUrl(item)
          : String(item?.data_url || item?.image_url || "").trim();
      const idAttr = item?.paragraph_id
        ? ` data-paragraph-id="${escapeHtml(item.paragraph_id)}"`
        : "";
      const caption = String(item?.image_caption || "").trim();
      if (url) {
        parts.push(
          `<p${idAttr}><img src="${escapeHtml(url)}" alt="${escapeHtml(caption || "Image")}"></p>`
        );
      } else {
        parts.push(
          `<p${idAttr} class="image-placeholder">[Image${caption ? `: ${escapeHtml(caption)}` : ""}]</p>`
        );
      }
      index += 1;
      continue;
    }

    if (isGenuineTableParagraph(item)) {
      flushList();
      const tableIndex = Number(item.table_index);
      const group = [];
      while (index < items.length && isGenuineTableParagraph(items[index]) && Number(items[index].table_index) === tableIndex) {
        group.push(items[index]);
        index += 1;
      }
      if (shouldRenderGroupAsTable(group)) {
        renderTableGroup(group);
      } else {
        console.info("[editor-table]", {
          sourceElementType: "session_paragraphs",
          detectedType: "paragraph_or_list",
          reason: "rejected_non_genuine_or_list_like_table_group",
          tableIndex,
          count: group.length,
          sample: String(group[0]?.text || "").slice(0, 80),
        });
        group.forEach((entry) => pushParagraph(entry?.text, entry?.paragraph_id));
      }
      continue;
    }

    if (item?.in_table || Number(item?.table_index) >= 0) {
      console.info("[editor-table]", {
        sourceElementType: "session_paragraph",
        detectedType: "paragraph",
        reason: "ignored_incomplete_table_flags",
        paragraphId: item?.paragraph_id,
        in_table: item?.in_table,
        table_index: item?.table_index,
        text: String(item?.text || "").slice(0, 80),
      });
    }

    pushParagraph(item?.text, item?.paragraph_id);
    index += 1;
  }

  flushList();
  return parts.join("") || "<p></p>";
}

/**
 * Collect API content_blocks from TipTap HTML.
 */
export function htmlToContentBlocks(html) {
  const root = document.createElement("div");
  root.innerHTML = String(html || "");
  const blocks = [];

  const pushText = (text, extras = {}) => {
    const value = String(text || "").replace(/\u00a0/g, " ").trim();
    if (!value && !extras.force) return;
    blocks.push({ type: "paragraph", text: value, ...extras });
  };

  const walk = (node) => {
    if (!(node instanceof HTMLElement)) return;
    const tag = node.tagName.toLowerCase();

    if (tag === "table") {
      const tableIndex = Number(node.getAttribute("data-table-index"));
      const rows = Array.from(node.querySelectorAll(":scope > tbody > tr, :scope > tr")).map((tr) =>
        Array.from(tr.querySelectorAll(":scope > th, :scope > td")).map((cell) => ({
          text: String(cell.innerText || cell.textContent || "")
            .replace(/\s+\n/g, "\n")
            .trim(),
          paragraph_id: String(cell.getAttribute("data-paragraph-id") || "").trim(),
        }))
      );
      blocks.push({
        type: "table",
        table_index: Number.isFinite(tableIndex) ? tableIndex : 0,
        rows,
      });
      return;
    }

    if (tag === "img") {
      blocks.push({
        type: "image",
        data_url: String(node.getAttribute("src") || ""),
        caption: String(node.getAttribute("alt") || "").trim(),
        paragraph_id: String(node.getAttribute("data-paragraph-id") || "").trim(),
      });
      return;
    }

    if (tag === "ul" || tag === "ol") {
      const startRaw = Number(node.getAttribute("start"));
      const start = Number.isFinite(startRaw) && startRaw > 0 ? startRaw : 1;
      Array.from(node.children).forEach((li, idx) => {
        if (!(li instanceof HTMLElement) || li.tagName.toLowerCase() !== "li") return;
        const prefix = tag === "ul" ? "- " : `${start + idx}. `;
        pushText(`${prefix}${String(li.innerText || li.textContent || "").trim()}`, {
          paragraph_id: String(li.getAttribute("data-paragraph-id") || "").trim(),
        });
      });
      return;
    }

    if (tag === "hr") {
      pushText("---");
      return;
    }

    if (tag === "blockquote") {
      pushText(String(node.innerText || node.textContent || "").trim());
      return;
    }

    if (/^h[1-6]$/.test(tag) || tag === "p") {
      const img = node.querySelector(":scope > img");
      if (img) {
        walk(img);
        return;
      }
      pushText(String(node.innerText || node.textContent || "").trim(), {
        paragraph_id: String(node.getAttribute("data-paragraph-id") || "").trim(),
      });
      return;
    }

    Array.from(node.children).forEach((child) => walk(child));
  };

  Array.from(root.childNodes).forEach((node) => {
    if (node.nodeType === Node.TEXT_NODE) {
      pushText(node.textContent || "");
      return;
    }
    if (node instanceof HTMLElement) walk(node);
  });

  return blocks.length ? blocks : [{ type: "paragraph", text: "" }];
}

/**
 * Create a TipTap editor bound to `element`.
 */
export function createTiptapSectionEditor({
  element,
  onUpdate,
  onBlur,
  placeholder = "Start writing…",
} = {}) {
  if (!element) throw new Error("TipTap mount element is required.");

  const editor = new Editor({
    element,
    extensions: [
      StarterKit.configure({
        heading: { levels: [1, 2, 3] },
        codeBlock: false,
      }),
      Underline,
      Link.configure({ openOnClick: false }),
      Image.configure({ inline: false, allowBase64: true }),
      Placeholder.configure({ placeholder }),
      Table.configure({ resizable: true }),
      TableRow,
      TableHeader,
      TableCell,
      TaskList,
      TaskItem.configure({ nested: true }),
    ],
    content: "<p></p>",
    editorProps: {
      attributes: {
        class: "tiptap-prosemirror",
        spellcheck: "true",
      },
    },
    onUpdate: ({ editor: active }) => {
      if (typeof onUpdate === "function") onUpdate(active);
    },
    onBlur: ({ event }) => {
      if (typeof onBlur === "function") onBlur(event);
    },
  });

  return {
    editor,
    getHtml: () => editor.getHTML(),
    getText: () => editor.getText(),
    setHtml: (html, { emitUpdate = false } = {}) => {
      editor.commands.setContent(String(html || "<p></p>"), { emitUpdate });
    },
    getContentBlocks: () => htmlToContentBlocks(editor.getHTML()),
    setContentFromBlocks: (blocks, options = {}) => {
      const html = blocksToSemanticHtml(blocks, options);
      editor.commands.setContent(html || "<p></p>", { emitUpdate: false });
    },
    setEditable: (value) => editor.setEditable(Boolean(value)),
    focus: () => editor.commands.focus("end"),
    chain: () => editor.chain(),
    isActive: (name, attrs) => editor.isActive(name, attrs),
    destroy: () => editor.destroy(),
  };
}

window.GxpTiptapSectionEditor = {
  createTiptapSectionEditor,
  blocksToSemanticHtml,
  htmlToContentBlocks,
};
