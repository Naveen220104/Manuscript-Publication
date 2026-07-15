from __future__ import annotations

import contextlib
import logging
import re
import shutil
from copy import deepcopy
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_PLACEHOLDER_RE = re.compile(r"^\s*\[[^\]]+\]\s*$")
_HAS_PLACEHOLDER_RE = re.compile(r"\[[^\]]{3,}\]")


def _safe_int(value: Any, *, default: int = -1) -> int:
    """Parse ints without treating ``0`` as missing (``0 or -1`` bug)."""
    if value is None or value == "":
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def export_preview_to_docx(
    preview_document: dict[str, Any],
    output_path: Path,
    *,
    template_path: str | Path | None = None,
    source_docx_path: str | Path | None = None,
) -> Path:
    """Serialize preview_document to DOCX.

    When ``template_path`` is a .docx, content is filled into a copy of that
    template so fonts, colors, heading styles, headers/footers, page setup,
    and title-page layout are preserved from the publication template.

    When ``source_docx_path`` is a .docx, manuscript tables are cloned by
    ``table_index`` so Preview keeps the original grid, borders, and widths.
    """
    template = Path(template_path) if template_path else None
    source = Path(source_docx_path) if source_docx_path else None
    source_tables = _load_source_table_elements(source)
    if template and template.is_file() and template.suffix.lower() == ".docx":
        try:
            return _export_into_template_docx(
                preview_document,
                output_path,
                template,
                source_tables=source_tables,
            )
        except Exception:
            logger.exception(
                "Template-styled export failed for %s; falling back to blank DOCX",
                template,
            )
    return _export_blank_docx(preview_document, output_path, source_tables=source_tables)


def build_preview_blocks_from_document(preview_document: dict[str, Any]) -> list[dict[str, Any]]:
    """Build linear blocks, coalescing ``in_table`` cells into ``type=table`` grids."""
    blocks: list[dict[str, Any]] = []
    paragraphs = list(preview_document.get("paragraphs") or [])
    index = 0
    while index < len(paragraphs):
        paragraph = paragraphs[index]
        block_type = str(paragraph.get("block_type") or "text").strip() or "text"
        text = str(paragraph.get("text") or "").strip()
        style_name = str(paragraph.get("style_name") or "")

        in_table = bool(paragraph.get("in_table"))
        table_index = _safe_int(paragraph.get("table_index"), default=-1)
        is_heading = bool(paragraph.get("is_heading") or style_name.lower().startswith("heading"))
        # Prefer visible list markers: if Word stored the mark in number_label only,
        # put it back into the paragraph text used for template fill / Preview.
        number_label = str(paragraph.get("number_label") or "").strip()
        if number_label and text and not re.match(r"^\s*\d+[.)]\s+", text):
            label = number_label if re.search(r"[.)]$", number_label) else f"{number_label}."
            text = f"{label} {text}".strip()
        # Never coalesce section headings into tables (bad enrichment can flag them in_table).
        if in_table and table_index >= 0 and not is_heading:
            table_paras: list[dict[str, Any]] = []
            while index < len(paragraphs):
                candidate = paragraphs[index]
                cand_index = _safe_int(candidate.get("table_index"), default=-1)
                cand_heading = bool(
                    candidate.get("is_heading")
                    or str(candidate.get("style_name") or "").lower().startswith("heading")
                )
                if not (
                    bool(candidate.get("in_table"))
                    and cand_index == table_index
                    and not cand_heading
                ):
                    break
                table_paras.append(candidate)
                index += 1
            rows = _rows_from_table_paragraphs(table_paras)
            if rows:
                blocks.append({"type": "table", "rows": rows, "table_index": table_index})
            continue

        if not text and block_type != "image":
            index += 1
            continue
        if block_type == "image":
            blocks.append(
                {
                    "type": "image",
                    "text": text or "[Image]",
                    "style": style_name,
                    "image_path": str(paragraph.get("image_path") or "").strip(),
                    "image_caption": str(paragraph.get("image_caption") or "").strip(),
                    "image_width": float(paragraph.get("image_width", 0.0) or 0.0),
                    "image_height": float(paragraph.get("image_height", 0.0) or 0.0),
                }
            )
            index += 1
            continue
        heading_level = 1
        try:
            heading_level = int(paragraph.get("heading_level") or 0)
        except (TypeError, ValueError):
            heading_level = 0
        if is_heading and heading_level <= 0:
            style_match = re.search(r"heading\s*(\d+)", style_name, flags=re.I)
            heading_level = int(style_match.group(1)) if style_match else 1
        blocks.append(
            {
                "type": "heading" if is_heading else "paragraph",
                "text": text,
                "style": style_name,
                "heading_level": max(1, heading_level) if is_heading else 0,
            }
        )
        index += 1
    return blocks


def _rows_from_table_paragraphs(paragraphs: list[dict[str, Any]]) -> list[list[str]]:
    """Reconstruct a row/col grid from cell paragraphs (uses row_index/cell_index when present)."""
    if not paragraphs:
        return []
    has_coords = any(
        _safe_int(p.get("row_index"), default=-1) >= 0
        and _safe_int(p.get("cell_index"), default=-1) >= 0
        for p in paragraphs
    )
    if has_coords:
        grid: dict[int, dict[int, str]] = {}
        max_row = -1
        max_col = -1
        for paragraph in paragraphs:
            row = _safe_int(paragraph.get("row_index"), default=-1)
            col = _safe_int(paragraph.get("cell_index"), default=-1)
            if row < 0 or col < 0:
                continue
            text = str(paragraph.get("text") or "").strip()
            existing = grid.setdefault(row, {}).get(col, "")
            grid[row][col] = f"{existing} {text}".strip() if existing and text else (existing or text)
            max_row = max(max_row, row)
            max_col = max(max_col, col)
        rows: list[list[str]] = []
        for row_i in range(max_row + 1):
            rows.append([grid.get(row_i, {}).get(col_i, "") for col_i in range(max_col + 1)])
        return [row for row in rows if any(str(cell).strip() for cell in row)]

    # Fallback: infer 2-column layout from even cell streams (common baseline tables).
    texts = [str(p.get("text") or "").strip() for p in paragraphs if str(p.get("text") or "").strip()]
    if not texts:
        return []
    col_count = 2 if len(texts) % 2 == 0 else 1
    rows = []
    for i in range(0, len(texts), col_count):
        rows.append(texts[i : i + col_count])
    return rows


def _export_blank_docx(
    preview_document: dict[str, Any],
    output_path: Path,
    *,
    source_tables: list[Any] | None = None,
) -> Path:
    from docx import Document
    from docx.shared import Inches

    document = Document()
    for block in build_preview_blocks_from_document(preview_document):
        block_type = str(block.get("type") or "paragraph")
        if block_type == "table":
            _place_table_block(document, block, source_tables=source_tables)
            continue
        if block_type == "image":
            _append_image(document, block, Inches)
            continue
        text = str(block.get("text") or "").strip()
        if not text:
            continue
        if block_type == "heading":
            if text.lower().rstrip(":") == "title page":
                continue
            try:
                level = int(block.get("heading_level") or 1)
            except (TypeError, ValueError):
                level = 1
            document.add_heading(text, level=max(1, min(9, level)))
        else:
            document.add_paragraph(text)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    document.save(str(output_path))
    logger.info("Exported preview DOCX (blank base) to %s", output_path)
    return output_path


def _export_into_template_docx(
    preview_document: dict[str, Any],
    output_path: Path,
    template_path: Path,
    *,
    source_tables: list[Any] | None = None,
) -> Path:
    """Fill manuscript content into the publication template while keeping its look."""
    from docx import Document
    from docx.oxml.ns import qn

    output_path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = output_path.with_suffix(f"{output_path.suffix}.tpltmp")
    shutil.copy2(template_path, temp_path)

    document = Document(str(temp_path))
    blocks = build_preview_blocks_from_document(preview_document)
    title_rows, preview_sections = _split_preview_sections(blocks)

    paragraphs = list(document.paragraphs)
    # Remove instructional banner so it is not treated as a title-page slot.
    if paragraphs and re.match(r"(?i)^\s*template\b", paragraphs[0].text or ""):
        el = paragraphs[0]._element
        parent = el.getparent()
        if parent is not None:
            parent.remove(el)
        paragraphs = list(document.paragraphs)

    # Matched sections only: keys present in BOTH the template and the manuscript rewrite.
    template_keys: set[str] = set()
    template_nested_keys: set[str] = set()
    template_children: dict[str, set[str]] = {}
    heading_stack: list[tuple[int, str]] = []
    for paragraph in document.paragraphs:
        style_name = str(getattr(getattr(paragraph, "style", None), "name", "") or "")
        text = str(paragraph.text or "").strip()
        if not text:
            continue
        if style_name.lower().startswith("heading") or _looks_like_heading(paragraph):
            key = _normalize_key(text)
            template_keys.add(key)
            level_match = re.search(r"heading\s*(\d+)", style_name, flags=re.I)
            level = int(level_match.group(1)) if level_match else (2 if _looks_like_heading(paragraph) else 1)
            while heading_stack and heading_stack[-1][0] >= level:
                heading_stack.pop()
            if heading_stack:
                parent_key = heading_stack[-1][1]
                template_children.setdefault(parent_key, set()).add(key)
            heading_stack.append((level, key))
            if level >= 2:
                template_nested_keys.add(key)

    manuscript_keys = {_normalize_key(s["heading"]) for s in preview_sections}
    manuscript_keys.update(s["key"] for s in preview_sections)

    def _key_in_template(key: str) -> bool:
        if key in template_keys:
            return True
        return any(alt in template_keys for alt in _alias_keys(key))

    keep_keys = {key for key in manuscript_keys if _key_in_template(key)}
    # Expand aliases so template "Background/Objectives" matches manuscript "Objectives".
    expanded: set[str] = set(keep_keys)
    for key in list(keep_keys):
        expanded.update(_alias_keys(key))
        for tpl_key in template_keys:
            if key in _alias_keys(tpl_key) or tpl_key in _alias_keys(key):
                expanded.add(tpl_key)
                expanded.add(key)
    keep_keys = expanded
    keep_keys.add("title page")
    # Keep Abstract when template has it and manuscript has Abstract or nested abstract slots.
    if "abstract" in template_keys:
        abstract_nested = template_children.get("abstract", set())
        has_nested_match = any(
            str(section.get("key") or "") in abstract_nested
            and int(section.get("level") or 1) > 1
            for section in preview_sections
        )
        if "abstract" in manuscript_keys or has_nested_match:
            keep_keys.add("abstract")

    # Queues store (heading_level, body) so Abstract H2 "Results" cannot steal
    # the top-level H1 Results chapter (same normalized key, different level).
    # Nested template slots are filled ONLY from real manuscript outline children
    # (level >= 2) — never by promoting plain title lines inside a parent body.
    matched_nested_keys = {
        key
        for key in (
            _normalize_key(str(item.get("heading") or ""))
            for item in preview_sections
            if int(item.get("level") or 1) >= 2
        )
        if key
        and (
            key in keep_keys
            or any(alt in keep_keys for alt in _alias_keys(key))
        )
    }
    unmatched_template_keys = {
        key
        for key in template_keys
        if key not in keep_keys
        and not any(alt in keep_keys for alt in _alias_keys(key))
    }
    matched_section_keys = set(keep_keys) | matched_nested_keys
    section_queues: dict[str, list[tuple[int, list[Any]]]] = {}
    for section in preview_sections:
        key = section["key"]
        if key not in keep_keys and not any(alt in keep_keys for alt in _alias_keys(key)):
            # Manuscript-only chapter outside the template — never surface in Preview.
            continue
        level = max(1, int(section.get("level") or 1))
        body = _strip_unmatched_template_title_lines(
            list(section["body"]),
            parent_key=key,
            unmatched_template_keys=unmatched_template_keys,
            matched_section_keys=matched_section_keys,
        )
        section_queues.setdefault(key, []).append((level, body))

    current_key = "title page"
    current_level = 1
    current_body: list[Any] = []
    stream_idx = 0
    matched_keys: set[str] = set()
    title_bits = _classify_title_rows(title_rows)
    affil_idx = 0
    written_title_texts: set[str] = set()
    drop_until_level: int | None = None
    remove_elements: list[Any] = []
    leftover_tables: list[dict[str, Any]] = []

    def normalize_body_item(item: Any) -> Any | None:
        if isinstance(item, dict) and item.get("type") == "table":
            rows = list(item.get("rows") or [])
            table_index = _safe_int(item.get("table_index"), default=-1)
            if rows or table_index >= 0:
                return {
                    "type": "table",
                    "rows": rows,
                    "table_index": table_index,
                }
            return None
        text = str(item or "").strip()
        return text if text else None

    def body_stream(body: list[Any]) -> list[Any]:
        items: list[Any] = []
        for raw in body:
            item = normalize_body_item(raw)
            if item is not None:
                items.append(item)
        return items

    def stream_remaining() -> bool:
        return stream_idx < len(current_body)

    def peek_item() -> Any | None:
        if not stream_remaining():
            return None
        return current_body[stream_idx]

    def take_next_texts() -> list[str]:
        nonlocal stream_idx
        texts: list[str] = []
        while stream_idx < len(current_body):
            item = current_body[stream_idx]
            if isinstance(item, dict):
                break
            texts.append(str(item))
            stream_idx += 1
        return texts

    def take_next_table() -> dict[str, Any] | None:
        nonlocal stream_idx
        if stream_idx < len(current_body) and isinstance(current_body[stream_idx], dict):
            item = current_body[stream_idx]
            stream_idx += 1
            return item
        return None

    def _pop_queue_body(key: str, *, prefer_level: int) -> list[Any] | None:
        queue = section_queues.get(key) or []
        if not queue:
            return None
        # Nested template slots (H2+) may only consume nested manuscript bodies.
        if prefer_level > 1:
            for index, (lvl, body) in enumerate(queue):
                if lvl >= prefer_level:
                    queue.pop(index)
                    matched_keys.add(key)
                    return body_stream(body)
            return None
        # Top-level template heading: prefer top-level manuscript body first.
        for index, (lvl, body) in enumerate(queue):
            if lvl <= 1:
                queue.pop(index)
                matched_keys.add(key)
                return body_stream(body)
        lvl, body = queue.pop(0)
        matched_keys.add(key)
        return body_stream(body)

    def take_section_body(key: str, *, prefer_level: int = 1) -> list[Any]:
        taken = _pop_queue_body(key, prefer_level=prefer_level)
        if taken is not None:
            return taken
        for alt in _alias_keys(key):
            if alt == key:
                continue
            taken = _pop_queue_body(alt, prefer_level=prefer_level)
            if taken is not None:
                matched_keys.add(alt)
                return taken
        return []

    def _queue_has_body(key: str, *, prefer_level: int) -> bool:
        queue = section_queues.get(key) or []
        if prefer_level > 1:
            return any(lvl >= prefer_level for lvl, body in queue if body)
        return any(bool(body) for _lvl, body in queue)

    def has_queued_body(key: str, *, prefer_level: int = 1) -> bool:
        if _queue_has_body(key, prefer_level=prefer_level):
            return True
        return any(
            _queue_has_body(alt, prefer_level=prefer_level)
            for alt in _alias_keys(key)
            if alt != key
        )

    def inject_stream_after(paragraph_element) -> None:
        """Write the full interleaved manuscript stream after a matched heading."""
        nonlocal stream_idx
        from docx.text.paragraph import Paragraph as SeedParagraph

        last_inserted = paragraph_element

        def place_node(node) -> None:
            nonlocal last_inserted
            last_inserted.addnext(node)
            last_inserted = node

        while stream_remaining():
            item = peek_item()
            if isinstance(item, dict):
                tbl = _build_table_element(
                    document, take_next_table() or item, source_tables=source_tables
                )
                if tbl is not None:
                    place_node(tbl)
                continue
            texts = take_next_texts()
            if not texts:
                stream_idx += 1
                continue
            for text_row in texts:
                new_el = deepcopy(paragraph_element)
                # Clear heading properties so injected body is normal text.
                p_pr = new_el.find(qn("w:pPr"))
                if p_pr is not None:
                    p_style = p_pr.find(qn("w:pStyle"))
                    if p_style is not None:
                        p_pr.remove(p_style)
                for child_el in list(new_el):
                    if child_el.tag != qn("w:pPr"):
                        new_el.remove(child_el)
                new_para = SeedParagraph(new_el, document)
                _set_paragraph_text(new_para, text_row, clear_italic=True)
                place_node(new_el)

    def heading_level_of(paragraph) -> int:
        style_name = str(getattr(getattr(paragraph, "style", None), "name", "") or "")
        match = re.search(r"heading\s*(\d+)", style_name, flags=re.I)
        if match:
            return max(1, int(match.group(1)))
        return 2 if _looks_like_heading(paragraph) else 1

    # Walk template: keep matched headings, inject manuscript stream, drop unmatched.
    body = document.element.body
    for child in list(body):
        if child.tag == qn("w:tbl"):
            if drop_until_level is not None:
                remove_elements.append(child)
                continue
            # Template tables under a matched section are unused after inject — drop.
            remove_elements.append(child)
            continue

        if child.tag != qn("w:p"):
            continue

        from docx.text.paragraph import Paragraph

        paragraph = Paragraph(child, document)
        text = str(paragraph.text or "").strip()
        style_name = str(getattr(getattr(paragraph, "style", None), "name", "") or "")
        is_heading = style_name.lower().startswith("heading") or _looks_like_heading(paragraph)
        level = heading_level_of(paragraph) if is_heading else current_level

        if drop_until_level is not None:
            if is_heading and text:
                new_key = _normalize_key(text)
                section_keep = new_key in keep_keys or any(
                    alt in keep_keys for alt in _alias_keys(new_key)
                )
                # Resume at the next peer/ancestor heading, or at a matched nested
                # section that still has its own manuscript queue (e.g. Statistical analysis).
                if level <= drop_until_level or (
                    section_keep and has_queued_body(new_key, prefer_level=level)
                ):
                    drop_until_level = None
                else:
                    remove_elements.append(paragraph._element)
                    continue
            else:
                remove_elements.append(paragraph._element)
                continue

        if is_heading and text and text.lower().rstrip(":") != "title page":
            new_key = _normalize_key(text)
            section_keep = new_key in keep_keys or any(
                alt in keep_keys for alt in _alias_keys(new_key)
            )

            if not section_keep:
                # Not in both documents — skip this template branch entirely.
                remove_elements.append(paragraph._element)
                drop_until_level = level
                current_body = []
                stream_idx = 0
                continue

            # Nested template heading only when the manuscript has that nested section.
            # Do not keep empty template scaffold (e.g. Setting and data sources).
            if level > 1 and not has_queued_body(new_key, prefer_level=level):
                remove_elements.append(paragraph._element)
                drop_until_level = level
                current_body = []
                stream_idx = 0
                continue

            current_key = new_key
            current_level = level
            current_body = take_section_body(new_key, prefer_level=level)
            stream_idx = 0
            if current_body:
                inject_stream_after(paragraph._element)
                stream_idx = len(current_body)
            # Always drop leftover template fillers under this heading until the next
            # matched peer / matched nested section with its own queue.
            drop_until_level = level
            continue

        if current_key == "title page":
            if _is_placeholder_text(text) or not text:
                lowered = text.lower()
                value = ""
                if "email:" in lowered or lowered.startswith("email"):
                    value = title_bits["email"]
                elif re.search(r"\[author", lowered) or "corresponding author]" in lowered:
                    value = title_bits["authors"]
                    if value:
                        _set_author_line_text(paragraph, value)
                        written_title_texts.add(_norm_cmp(value))
                        continue
                elif re.match(r"^\d+\s*", text) and "[" in text:
                    if affil_idx < len(title_bits["affiliations"]):
                        value = title_bits["affiliations"][affil_idx]
                        affil_idx += 1
                elif "full title" in lowered or (text.startswith("[") and "title" in lowered):
                    value = title_bits["title"]
                elif title_bits["title"] and _norm_cmp(title_bits["title"]) not in written_title_texts:
                    value = title_bits["title"]
                if value:
                    _set_paragraph_text(paragraph, value)
                    written_title_texts.add(_norm_cmp(value))
                elif _is_placeholder_text(text):
                    _set_paragraph_text(paragraph, "")
            continue

        if re.match(r"(?i)^keywords\s*:", text):
            keyword_body = take_section_body("keywords")
            if keyword_body:
                texts = [str(item) for item in keyword_body if isinstance(item, str) and str(item).strip()]
                value = texts[0] if texts else ""
                _set_paragraph_text(
                    paragraph,
                    value if value.lower().startswith("keywords") else f"Keywords: {value}",
                    clear_italic=True,
                )
            else:
                remove_elements.append(paragraph._element)
            continue

        # Any leftover template placeholders under a matched heading are obsolete
        # after inject_stream_after — remove them.
        if _is_placeholder_text(text) or not text:
            remove_elements.append(paragraph._element)

    for el in remove_elements:
        parent = el.getparent()
        if parent is not None:
            parent.remove(el)

    # Extra affiliations beyond the template sample slots — insert after the last filled affiliation.
    extra_affils = title_bits["affiliations"][affil_idx:]
    if extra_affils:
        last_affil = None
        for candidate in document.paragraphs:
            cand = str(candidate.text or "").strip()
            if cand and re.match(r"^\d+\s+", cand):
                last_affil = candidate
            if "contributed equally" in cand.lower() or _normalize_key(cand) == "abstract":
                break
        if last_affil is not None:
            _insert_paragraphs_after(last_affil, extra_affils)
        else:
            for row in extra_affils:
                document.add_paragraph(row)

    # Final sweep: drop leftover unmatched template headings that lost style info.
    orphan_titles = {
        key
        for key in template_keys
        if key not in keep_keys
        and not any(alt in keep_keys for alt in _alias_keys(key))
    }
    for paragraph in list(document.paragraphs):
        key = _normalize_key(paragraph.text or "")
        if key in orphan_titles:
            style_name = str(getattr(getattr(paragraph, "style", None), "name", "") or "")
            if not (
                style_name.lower().startswith("heading")
                or _looks_like_heading(paragraph)
            ):
                continue
            el = paragraph._element
            parent = el.getparent()
            if parent is not None:
                parent.remove(el)

    document.save(str(temp_path))
    _atomic_replace(temp_path, output_path)
    logger.info("Filled publication template %s → %s", template_path, output_path)
    return output_path


def _split_preview_sections(
    blocks: list[dict[str, Any]],
) -> tuple[list[str], list[dict[str, Any]]]:
    title_rows: list[str] = []
    sections: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    saw_body_heading = False

    for block in blocks:
        block_type = str(block.get("type") or "paragraph")
        if block_type == "image":
            continue
        if block_type == "table":
            if current is None:
                current = {
                    "heading": "Body",
                    "key": "body",
                    "level": 1,
                    "body": [],
                }
                sections.append(current)
            current["body"].append(
                {
                    "type": "table",
                    "rows": list(block.get("rows") or []),
                    "table_index": _safe_int(block.get("table_index"), default=-1),
                }
            )
            continue
        text = str(block.get("text") or "").strip()
        if not text:
            continue
        if block_type == "heading":
            if text.lower().rstrip(":") == "title page":
                current = None
                continue
            saw_body_heading = True
            current = {
                "heading": text,
                "key": _normalize_key(text),
                "level": int(block.get("heading_level") or 1),
                "body": [],
            }
            sections.append(current)
            continue
        if not saw_body_heading:
            title_rows.append(text)
            continue
        if current is None:
            current = {
                "heading": "Body",
                "key": "body",
                "level": 1,
                "body": [],
            }
            sections.append(current)
        current["body"].append(text)

    return title_rows, sections


def _classify_title_rows(rows: list[str]) -> dict[str, Any]:
    title = ""
    authors = ""
    affiliations: list[str] = []
    email = ""
    for row in rows:
        text = str(row or "").strip()
        if not text:
            continue
        lowered = text.lower()
        if lowered.startswith("email"):
            email = text
            continue
        if (
            "contributed equally" in lowered
            or lowered.startswith("* corresponding")
            or (text.lstrip().startswith(("‡", "†", "*")) and len(text) < 80)
        ):
            continue
        if re.match(r"^\d+\s+", text):
            affiliations.append(text)
            continue
        if not title:
            title = text
            continue
        if not authors:
            authors = text
            continue
        affiliations.append(text)
    return {
        "title": title,
        "authors": authors,
        "affiliations": affiliations,
        "email": email,
    }


def _norm_cmp(value: str) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip().lower()


def _normalize_key(value: str) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip().lower()
    text = re.sub(r"^\d+(?:\.\d+)*\.?\s*", "", text)
    text = text.rstrip(":").strip().replace("&", " and ")
    text = re.sub(r"\s+", " ", text).strip()
    aliases = {
        "summary": "abstract",
        "executive summary": "abstract",
        "method": "methods",
        "findings": "results",
        "objective": "objectives",
        "background/objectives": "objectives",
        "background / objectives": "objectives",
        "background and objectives": "objectives",
        "aims": "objectives",
        "aim": "objectives",
        # Keep conclusion vs conclusions distinct for template slots.
    }
    return aliases.get(text, text)


def _alias_keys(key: str) -> list[str]:
    mapping = {
        "objectives": ["objectives", "background/objectives", "objective"],
        "methods": ["methods", "method"],
        "results": ["results", "findings"],
        "conclusions": ["conclusions", "conclusion"],
        "conclusion": ["conclusion", "conclusions"],
        "abstract": ["abstract", "summary"],
        "materials and methods": ["materials and methods"],
    }
    return mapping.get(key, [key])


def _strip_unmatched_template_title_lines(
    body: list[Any],
    *,
    parent_key: str,
    unmatched_template_keys: set[str],
    matched_section_keys: set[str],
) -> list[Any]:
    """Drop unmatched publication-template headings (and their bodies) from a section.

    Manuscript sections sometimes embed titles that belong to other template slots
    (e.g. ``Supporting information`` under Conclusion, or Materials scaffold H2s).
    Those titles are not matched outline sections for this Preview fill, so remove
    the title line and everything until the next template heading boundary.
    """
    parent_aliases = {parent_key, *_alias_keys(parent_key)}
    title_keys = unmatched_template_keys | matched_section_keys
    out: list[Any] = []
    skipping = False
    for raw in body:
        if isinstance(raw, dict):
            if not skipping:
                out.append(raw)
            continue
        text = str(raw or "").strip()
        if not text:
            continue
        key = _normalize_key(text)
        if key in parent_aliases:
            continue
        is_template_title = (
            key in title_keys
            and len(text) < 140
            and not re.search(r"[.?!]$", text)
        )
        if is_template_title:
            if key in matched_section_keys and key not in unmatched_template_keys:
                # Real matched sibling/nested outline heading duplicated in body.
                skipping = False
                continue
            # Unmatched template slot leaked into this body — drop title + content.
            skipping = True
            continue
        if skipping:
            continue
        out.append(raw)
    return out


def _is_placeholder_text(text: str) -> bool:
    value = str(text or "").strip()
    if not value:
        return False
    lowered = value.lower()
    # Template scaffold copy under References / similar sections.
    if "list references in vancouver" in lowered or "example format below" in lowered:
        return True
    if _PLACEHOLDER_RE.match(value):
        return True
    if _HAS_PLACEHOLDER_RE.search(value) and len(value) < 220:
        return True
    return False


def _looks_like_heading(paragraph) -> bool:
    style_name = str(getattr(getattr(paragraph, "style", None), "name", "") or "").lower()
    if style_name.startswith("heading"):
        return True
    text = str(paragraph.text or "").strip()
    if not text or len(text) > 90:
        return False
    # Never treat template placeholders as headings (title placeholders are often bold).
    if _is_placeholder_text(text):
        return False
    nonempty = [r for r in paragraph.runs if str(r.text or "").strip()]
    if not nonempty:
        return False
    return all(r.bold for r in nonempty)


def _set_paragraph_text(paragraph, new_text: str, *, clear_italic: bool = False) -> None:
    text = str(new_text or "")
    runs = list(paragraph.runs)
    if not runs:
        run = paragraph.add_run(text)
        if clear_italic:
            run.italic = False
        return
    runs[0].text = text
    if clear_italic:
        runs[0].italic = False
    for run in runs[1:]:
        run.text = ""
        if clear_italic:
            run.italic = False


_AUTHOR_AFFILIATION_MARK = re.compile(r"(\d+(?:,\d+)*(?:[‡†*]+)?)")


def _set_author_line_text(paragraph, authors_text: str) -> None:
    """Write the author line, marking affiliation indices as superscripts (template look)."""
    text = str(authors_text or "")
    parts = _AUTHOR_AFFILIATION_MARK.split(text)
    if len(parts) <= 1:
        _set_paragraph_text(paragraph, text)
        return

    # Preserve run formatting from the template slot (font size/name).
    seed = list(paragraph.runs)
    base_font_name = None
    base_font_size = None
    if seed:
        try:
            base_font_name = seed[0].font.name
            base_font_size = seed[0].font.size
        except Exception:
            pass

    # Clear existing runs.
    for run in list(paragraph.runs):
        el = run._element
        parent = el.getparent()
        if parent is not None:
            parent.remove(el)

    for part in parts:
        if not part:
            continue
        run = paragraph.add_run(part)
        if base_font_name:
            run.font.name = base_font_name
        if base_font_size is not None:
            run.font.size = base_font_size
        if re.fullmatch(r"\d+(?:,\d+)*(?:[‡†*]+)?", part):
            run.font.superscript = True


def _insert_paragraphs_after(paragraph, texts: list[str], *, clear_italic: bool = False) -> None:
    from docx.text.paragraph import Paragraph

    anchor = paragraph._element
    for text in texts:
        if not str(text or "").strip():
            continue
        new_el = deepcopy(paragraph._element)
        new_para = Paragraph(new_el, paragraph._parent)
        _set_paragraph_text(new_para, text, clear_italic=clear_italic)
        anchor.addnext(new_el)
        anchor = new_el


def _insert_paragraphs_before(paragraph, texts: list[str], *, seed) -> None:
    from docx.text.paragraph import Paragraph

    for text in reversed(list(texts)):
        if not str(text or "").strip():
            continue
        new_el = deepcopy(seed._element)
        new_para = Paragraph(new_el, seed._parent)
        _set_paragraph_text(new_para, text)
        paragraph._element.addprevious(new_el)


def _append_image(document, block: dict[str, Any], inches_cls) -> None:
    image_path = str(block.get("image_path") or "").strip()
    if image_path and Path(image_path).is_file():
        try:
            document.add_picture(image_path, width=inches_cls(5.5))
        except Exception:
            logger.exception("Could not embed image %s", image_path)
    caption = str(block.get("image_caption") or "").strip()
    if caption:
        document.add_paragraph(caption)


def _load_source_table_elements(source_path: Path | None) -> list[Any]:
    """Return deepcopy'd ``w:tbl`` elements from the manuscript DOCX in document order."""
    if source_path is None or not Path(source_path).is_file() or Path(source_path).suffix.lower() != ".docx":
        return []
    try:
        from docx import Document
        from docx.oxml.ns import qn

        document = Document(str(source_path))
        return [
            deepcopy(child)
            for child in document.element.body
            if child.tag == qn("w:tbl")
        ]
    except Exception:
        logger.exception("Could not load source tables from %s", source_path)
        return []


def _clone_source_table_element(
    source_tables: list[Any] | None, table_index: int
) -> Any | None:
    if not source_tables:
        return None
    if table_index < 0 or table_index >= len(source_tables):
        return None
    return deepcopy(source_tables[table_index])


def _set_table_grid_borders(tbl_element) -> None:
    """Ensure a visible Table Grid-like border for reconstructed tables."""
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    tbl_pr = tbl_element.tblPr
    if tbl_pr is None:
        tbl_pr = OxmlElement("w:tblPr")
        tbl_element.insert(0, tbl_pr)
    borders = tbl_pr.find(qn("w:tblBorders"))
    if borders is None:
        borders = OxmlElement("w:tblBorders")
        tbl_pr.append(borders)
    for edge in ("top", "left", "bottom", "right", "insideH", "insideV"):
        tag = qn(f"w:{edge}")
        node = borders.find(tag)
        if node is None:
            node = OxmlElement(f"w:{edge}")
            borders.append(node)
        node.set(qn("w:val"), "single")
        node.set(qn("w:sz"), "8")
        node.set(qn("w:space"), "0")
        node.set(qn("w:color"), "000000")


def _set_equal_column_widths(tbl_element, col_count: int, *, total_twips: int = 9360) -> None:
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    if col_count <= 0:
        return
    width = max(720, int(total_twips // col_count))
    grid = tbl_element.tblGrid
    if grid is None:
        grid = OxmlElement("w:tblGrid")
        tbl_pr = tbl_element.tblPr
        if tbl_pr is not None:
            tbl_pr.addnext(grid)
        else:
            tbl_element.insert(0, grid)
    for child in list(grid):
        grid.remove(child)
    for _ in range(col_count):
        col = OxmlElement("w:gridCol")
        col.set(qn("w:w"), str(width))
        grid.append(col)
    for row in tbl_element.findall(qn("w:tr")):
        for tc in row.findall(qn("w:tc")):
            tc_pr = tc.find(qn("w:tcPr"))
            if tc_pr is None:
                tc_pr = OxmlElement("w:tcPr")
                tc.insert(0, tc_pr)
            tc_w = tc_pr.find(qn("w:tcW"))
            if tc_w is None:
                tc_w = OxmlElement("w:tcW")
                tc_pr.append(tc_w)
            tc_w.set(qn("w:w"), str(width))
            tc_w.set(qn("w:type"), "dxa")


def _append_table(document, rows: list[list[str]]):
    if not rows:
        return None
    cols = max((len(r) for r in rows), default=1) or 1
    table = document.add_table(rows=len(rows), cols=cols)
    try:
        table.style = "Table Grid"
    except Exception:
        pass
    _set_table_grid_borders(table._tbl)
    _set_equal_column_widths(table._tbl, cols)
    for ri, row in enumerate(rows):
        for ci in range(cols):
            value = row[ci] if ci < len(row) else ""
            cell = table.rows[ri].cells[ci]
            _set_cell_text(cell, value)
            if ri == 0:
                for paragraph in cell.paragraphs:
                    for run in paragraph.runs:
                        run.bold = True
    return table


def _build_table_element(
    document,
    table_spec: dict[str, Any] | list[list[str]],
    *,
    source_tables: list[Any] | None = None,
):
    """Return a ``w:tbl`` element — cloned from manuscript when possible."""
    if isinstance(table_spec, list):
        table_spec = {"rows": table_spec, "table_index": -1}
    table_index = _safe_int(table_spec.get("table_index"), default=-1)
    cloned = _clone_source_table_element(source_tables, table_index)
    if cloned is not None:
        return cloned
    rows = list(table_spec.get("rows") or [])
    table = _append_table(document, rows)
    if table is None:
        return None
    tbl = table._tbl
    parent = tbl.getparent()
    if parent is not None:
        parent.remove(tbl)
    return tbl


def _place_table_block(
    document,
    table_spec: dict[str, Any],
    *,
    source_tables: list[Any] | None = None,
) -> None:
    tbl = _build_table_element(document, table_spec, source_tables=source_tables)
    if tbl is None:
        return
    document.element.body.append(tbl)


def _table_element_is_placeholder(tbl_element) -> bool:
    from docx.oxml.ns import qn

    texts: list[str] = []
    for node in tbl_element.iter(qn("w:t")):
        value = str(node.text or "").strip()
        if value:
            texts.append(value)
    if not texts:
        return True
    placeholderish = sum(1 for t in texts if _is_placeholder_text(t) or t.lower() in {"characteristic", "value"})
    # Header + placeholder rows → treat as template sample table.
    return placeholderish >= max(1, len(texts) // 2)


def _set_cell_text(cell, value: str) -> None:
    text = str(value or "")
    paragraphs = list(cell.paragraphs)
    if not paragraphs:
        cell.text = text
        return
    _set_paragraph_text(paragraphs[0], text, clear_italic=True)
    # Clear extra paragraphs in the cell so leftover placeholder lines disappear.
    for paragraph in paragraphs[1:]:
        _set_paragraph_text(paragraph, "", clear_italic=True)


def _fill_or_replace_table_element(
    document,
    tbl_element,
    table_spec: dict[str, Any] | list[list[str]],
    *,
    source_tables: list[Any] | None = None,
) -> None:
    """Replace template placeholder tables with manuscript tables (cloned when possible)."""
    new_tbl = _build_table_element(document, table_spec, source_tables=source_tables)
    if new_tbl is None:
        return
    parent = tbl_element.getparent()
    if parent is None:
        return
    tbl_element.addnext(new_tbl)
    parent.remove(tbl_element)


def _insert_table_after_paragraph(document, paragraph, rows: list[list[str]]) -> None:
    """Create a table and move its XML node to sit after ``paragraph``."""
    if not rows:
        return
    table = _append_table(document, rows)
    if table is None:
        return
    tbl = table._tbl
    parent = tbl.getparent()
    if parent is not None:
        parent.remove(tbl)
    paragraph._element.addnext(tbl)


def _atomic_replace(temp_path: Path, output_path: Path) -> None:
    try:
        temp_path.replace(output_path)
    except Exception:
        shutil.copy2(temp_path, output_path)
        with contextlib.suppress(Exception):
            temp_path.unlink(missing_ok=True)
