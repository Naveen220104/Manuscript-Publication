"""Apply rewrite suggestions directly to a working DOCX copy (format-preserving)."""
from __future__ import annotations

import copy
import contextlib
import logging
import os
import re
import shutil
import time
from pathlib import Path
from typing import Any

from docx.oxml.ns import qn

from rewrite_engine.docx_numbering import count_numpr_in_docx, iter_paragraphs_in_document_order, preview_numbering_is_corrupt
from rewrite_engine.docx_html_preview import _iter_body_blocks
from rewrite_engine.optimization_result import suggestion_apply_mode, suggestion_texts

logger = logging.getLogger(__name__)

IMAGE_ACTIONS = {"crop_image", "merge_images_side_by_side", "optimize_image"}
_DRAWING_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
_PIC_NS = "http://schemas.openxmlformats.org/drawingml/2006/picture"
_DOCX_SAVE_RETRIES = 8
MAX_SAFE_MERGE = 12


def _paragraph_looks_like_heading(paragraph) -> bool:
    style_name = ""
    try:
        style_name = str(paragraph.style.name or "") if paragraph.style is not None else ""
    except Exception:
        style_name = ""
    if style_name.lower().startswith("heading"):
        return True
    text = _norm_text(paragraph.text)
    # Numbered section titles like "6.1 General Information" — treat as boundary.
    if re.match(r"^\d+(?:\.\d+){0,3}\s+[A-Z].{0,80}$", text):
        return True
    return False


def _reader_id_map(document) -> dict[int, str]:
    mapping: dict[int, str] = {}
    for index, paragraph in enumerate(_iter_reader_paragraphs(document), start=1):
        mapping[id(paragraph._element)] = f"p-{index}"
    return mapping


def _allowed_merge_id_set(suggestion: dict[str, Any]) -> set[str]:
    """IDs that Accept is allowed to rewrite/delete for this suggestion."""
    allowed: set[str] = set()
    for item in suggestion.get("merge_paragraph_ids") or []:
        value = str(item or "").strip()
        if value:
            allowed.add(value)
    target = str(suggestion.get("target_paragraph_id") or suggestion.get("paragraph_id") or "").strip()
    if target:
        allowed.add(target)
    for item in suggestion.get("section_paragraph_ids") or []:
        value = str(item or "").strip()
        if value:
            allowed.add(value)
    return allowed


def _contiguous_window_around_anchor(
    ordered_paragraphs: list[Any],
    *,
    anchor: Any | None,
    max_count: int = MAX_SAFE_MERGE,
    document=None,
) -> list[Any]:
    """Keep only a contiguous body run around the anchor; stop at headings.

    When ``document`` is provided, also stop if a heading exists *between*
    two candidate paragraphs in full document order (even if that heading
    was previously filtered out of ``ordered_paragraphs``).
    """
    if not ordered_paragraphs:
        return []

    between_blocked: set[tuple[int, int]] = set()
    if document is not None:
        full = list(_iter_reader_paragraphs(document))
        full_index = {id(p._element): i for i, p in enumerate(full)}
        for left, right in zip(ordered_paragraphs, ordered_paragraphs[1:]):
            li = full_index.get(id(left._element))
            ri = full_index.get(id(right._element))
            if li is None or ri is None or ri <= li:
                continue
            if any(_paragraph_looks_like_heading(full[i]) for i in range(li + 1, ri)):
                between_blocked.add((id(left._element), id(right._element)))

    def _blocked_pair(a: Any, b: Any) -> bool:
        return (id(a._element), id(b._element)) in between_blocked

    if anchor is None or id(anchor._element) not in {id(p._element) for p in ordered_paragraphs}:
        window: list[Any] = []
        for paragraph in ordered_paragraphs:
            if _paragraph_looks_like_heading(paragraph):
                if window:
                    break
                continue
            if not _norm_text(paragraph.text):
                if window:
                    break
                continue
            if window and _blocked_pair(window[-1], paragraph):
                break
            window.append(paragraph)
            if len(window) >= max_count:
                break
        return window

    index = next(i for i, p in enumerate(ordered_paragraphs) if id(p._element) == id(anchor._element))
    start = index
    while start > 0:
        previous = ordered_paragraphs[start - 1]
        if _paragraph_looks_like_heading(previous) or not _norm_text(previous.text):
            break
        if _blocked_pair(previous, ordered_paragraphs[start]):
            break
        start -= 1
        if index - start + 1 >= max_count:
            break
    end = index
    while end + 1 < len(ordered_paragraphs):
        nxt = ordered_paragraphs[end + 1]
        if _paragraph_looks_like_heading(nxt) or not _norm_text(nxt.text):
            break
        if _blocked_pair(ordered_paragraphs[end], nxt):
            break
        end += 1
        if end - start + 1 >= max_count:
            break
    window = [
        p
        for p in ordered_paragraphs[start : end + 1]
        if not _paragraph_looks_like_heading(p) and _norm_text(p.text)
    ]
    if len(window) > max_count:
        anchor_pos = next((i for i, p in enumerate(window) if id(p._element) == id(anchor._element)), 0)
        left = max(0, min(anchor_pos, len(window) - max_count))
        window = window[left : left + max_count]
    return window


def _find_paragraphs_by_source_texts(
    document,
    source_texts: list[str],
    *,
    allowed_ids: set[str] | None = None,
    id_by_element: dict[int, str] | None = None,
) -> list[Any]:
    """Locate live paragraph objects by normalized text (order preserved, first match each)."""
    needles = [_strip_list_marker(item) for item in source_texts if _strip_list_marker(item)]
    if not needles:
        needles = [_norm_text(item) for item in source_texts if _norm_text(item)]
    if not needles:
        return []
    remaining = list(needles)
    found: list[Any] = []
    id_map = id_by_element or _reader_id_map(document)
    for paragraph in _iter_reader_paragraphs(document):
        if _paragraph_looks_like_heading(paragraph):
            continue
        if allowed_ids:
            pid = id_map.get(id(paragraph._element), "")
            if pid and pid not in allowed_ids:
                continue
        text = _strip_list_marker(paragraph.text) or _norm_text(paragraph.text)
        if not text or not remaining:
            continue
        for idx, needle in enumerate(remaining):
            if text == needle or (len(needle) > 12 and (needle[:80] in text or text[:80] in needle)):
                found.append(paragraph)
                remaining.pop(idx)
                break
        if len(found) >= MAX_SAFE_MERGE:
            break
    return found


def _resolve_merge_paragraphs(document, suggestion: dict[str, Any]) -> tuple[list[Any], dict[str, Any]]:
    """Return paragraph objects to merge (document order) + diagnostics.

    Section-safe rules:
    - Prefer the suggestion's merge_paragraph_ids as an allowlist
    - Never include headings (protects the next section title)
    - Keep only a contiguous window around the target (no document-wide jumps)
    - Fail closed when multi-line merges resolve to <2 paragraphs
    """
    target_paragraph_id = str(suggestion.get("target_paragraph_id") or suggestion.get("paragraph_id") or "").strip()
    merge_ids = [str(item) for item in (suggestion.get("merge_paragraph_ids") or []) if str(item).strip()]
    if target_paragraph_id and target_paragraph_id not in merge_ids:
        merge_ids = [target_paragraph_id] + merge_ids

    # Oversized ID lists from bad upstream mapping — keep only around the target.
    if len(merge_ids) > MAX_SAFE_MERGE and target_paragraph_id in merge_ids:
        anchor_i = merge_ids.index(target_paragraph_id)
        left = max(0, anchor_i - MAX_SAFE_MERGE // 2)
        merge_ids = merge_ids[left : left + MAX_SAFE_MERGE]
    elif len(merge_ids) > MAX_SAFE_MERGE:
        merge_ids = merge_ids[:MAX_SAFE_MERGE]

    allowed_ids = set(merge_ids) | _allowed_merge_id_set(suggestion)
    # If section ids are huge, still prefer the explicit merge_ids list when present.
    if merge_ids and len(merge_ids) <= MAX_SAFE_MERGE:
        allowed_ids = set(merge_ids)

    id_map = _reader_id_map(document)
    by_id: list[Any] = []
    seen_el: set[int] = set()
    for pid in merge_ids:
        paragraph = _paragraph_by_reader_id(document, pid)
        if paragraph is None or _paragraph_looks_like_heading(paragraph):
            continue
        el_id = id(paragraph._element)
        if el_id in seen_el:
            continue
        seen_el.add(el_id)
        by_id.append(paragraph)

    source_texts = _merge_source_texts(suggestion)
    by_text = _find_paragraphs_by_source_texts(
        document,
        source_texts,
        allowed_ids=allowed_ids if allowed_ids else None,
        id_by_element=id_map,
    )

    if len(by_id) >= 2:
        resolved = by_id
        resolve_method = "paragraph_id"
    elif len(by_text) >= 2:
        resolved = by_text
        resolve_method = "text"
    else:
        resolved = by_id or by_text
        resolve_method = "partial"

    body_order = {id(p._element): idx for idx, p in enumerate(_iter_reader_paragraphs(document), start=1)}
    resolved = sorted(resolved, key=lambda p: body_order.get(id(p._element), 10**9))
    # Drop headings and empty paras if any slipped in.
    resolved = [p for p in resolved if not _paragraph_looks_like_heading(p) and _norm_text(p.text)]

    anchor = _paragraph_by_reader_id(document, target_paragraph_id) if target_paragraph_id else None
    if anchor is None and resolved:
        anchor = resolved[0]
    resolved = _contiguous_window_around_anchor(
        resolved,
        anchor=anchor,
        max_count=MAX_SAFE_MERGE,
        document=document,
    )

    # Final allowlist filter — never delete outside declared merge/section ids when provided.
    if allowed_ids:
        filtered = []
        for paragraph in resolved:
            pid = id_map.get(id(paragraph._element), "")
            if not pid or pid in allowed_ids:
                filtered.append(paragraph)
        if len(filtered) >= 2 or not resolved:
            resolved = filtered

    expected_lines = max(len(source_texts), len(merge_ids), 2)
    if expected_lines >= 2 and len(resolved) < 2:
        resolve_method = "partial"

    diagnostics = {
        "source_paragraph_ids": merge_ids,
        "resolved_count": len(resolved),
        "resolve_method": resolve_method,
        "source_text_count": len(source_texts),
        "section_safe": True,
    }
    return resolved, diagnostics


def _apply_merge_in_place(document, suggestion: dict[str, Any]) -> tuple[list[str], dict[str, Any]]:
    """
    Merge: replace first source paragraph text in place, delete remaining sources.
    Never append at section/document end. Never delete headings / next-section titles.
    """
    _, optimized_text = suggestion_texts(suggestion)
    cleaned = _clean_rewritten_text(optimized_text)
    if not cleaned:
        raise ValueError("merge_paragraphs requires non-empty optimized_text.")

    before_count = len(document.paragraphs)
    resolved, diagnostics = _resolve_merge_paragraphs(document, suggestion)
    if len(resolved) < 2:
        raise ValueError(
            "merge_paragraphs could not safely resolve source paragraphs inside the target section "
            f"(ids={diagnostics.get('source_paragraph_ids')}, method={diagnostics.get('resolve_method')})."
        )

    keep = resolved[0]
    parent = keep._element.getparent()
    insertion_index = list(parent).index(keep._element) if parent is not None else -1

    _replace_runs_text_preserving_ppr(keep, cleaned)
    removed = 0
    cleared = 0
    target_id = str(suggestion.get("target_paragraph_id") or "").strip()
    changed_ids: list[str] = [target_id] if target_id else []

    for paragraph in resolved[1:]:
        if _paragraph_looks_like_heading(paragraph):
            continue
        mode = _clear_or_delete_paragraph(paragraph)
        if mode == "cleared_table_cell":
            cleared += 1
        else:
            removed += 1

    after_count = len(document.paragraphs)
    diagnostics.update(
        {
            "insertion_index": insertion_index,
            "removed_paragraph_count": removed,
            "cleared_table_cell_count": cleared,
            "inserted_paragraph_index": insertion_index,
            "resulting_paragraph_count": after_count,
            "paragraph_count_before": before_count,
            "kept_text_preview": cleaned[:120],
            "table_safe": True,
        }
    )
    logger.info(
        "merge_apply_diagnostics suggestion_id=%s source_ids=%s resolved=%s removed=%s cleared_cells=%s "
        "insertion_index=%s before=%s after=%s method=%s",
        suggestion.get("suggestion_id"),
        diagnostics.get("source_paragraph_ids"),
        diagnostics.get("resolved_count"),
        removed,
        cleared,
        insertion_index,
        before_count,
        after_count,
        diagnostics.get("resolve_method"),
    )
    merge_ids = [str(item) for item in (suggestion.get("merge_paragraph_ids") or []) if str(item).strip()]
    if target_id and target_id not in merge_ids:
        merge_ids = [target_id] + merge_ids
    return (merge_ids or changed_ids), diagnostics


def _is_file_lock_error(exc: BaseException) -> bool:
    if isinstance(exc, PermissionError):
        return True
    if isinstance(exc, OSError) and getattr(exc, "errno", None) in {13, 16}:
        return True
    if isinstance(exc, OSError) and getattr(exc, "winerror", None) in {32, 33}:
        return True
    return False


def _atomic_replace_file(source: Path, destination: Path, *, retries: int = _DOCX_SAVE_RETRIES) -> None:
    """Copy or move source onto destination with retries for transient Windows file locks."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    last_error: BaseException | None = None
    for attempt in range(retries):
        try:
            os.replace(source, destination)
            return
        except FileNotFoundError:
            shutil.copy2(source, destination)
            with contextlib.suppress(Exception):
                source.unlink()
            return
        except Exception as exc:
            if not _is_file_lock_error(exc):
                raise
            last_error = exc
            time.sleep(0.2 * (attempt + 1))
    raise PermissionError(f"Could not update {destination}: {last_error}") from last_error


def _save_document_atomic(document, docx_path: Path, *, retries: int = _DOCX_SAVE_RETRIES) -> None:
    """Save DOCX via temp file + atomic replace to avoid partial writes and survive brief locks."""
    docx_path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = docx_path.with_suffix(f"{docx_path.suffix}.tmp")
    last_error: BaseException | None = None
    for attempt in range(retries):
        try:
            document.save(str(temp_path))
            _atomic_replace_file(temp_path, docx_path, retries=3)
            return
        except Exception as exc:
            last_error = exc
            with contextlib.suppress(Exception):
                if temp_path.is_file():
                    temp_path.unlink()
            if not _is_file_lock_error(exc):
                raise
            time.sleep(0.2 * (attempt + 1))
    raise PermissionError(
        f"Could not save preview DOCX at {docx_path}. Close Microsoft Word if it has the file open."
    ) from last_error


def paragraph_id_to_number(paragraph_id: str) -> int | None:
    match = re.match(r"^p-(\d+)$", str(paragraph_id or "").strip())
    return int(match.group(1)) if match else None


def _norm_text(value: str) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip().lower()


def _strip_list_marker(value: str) -> str:
    """Normalize PDF/DOCX list lines: 'a. foo' / '1. foo' → 'foo'."""
    text = _norm_text(value)
    return re.sub(r"^(?:[a-z]\.|[0-9]+(?:\.[0-9]+)*\.|[ivxlcdm]+\.)\s+", "", text, flags=re.IGNORECASE)


def _iter_reader_paragraphs(document):
    """Same traversal order as document_reader._read_docx (body + table cells)."""
    return iter_paragraphs_in_document_order(document)


def _paragraph_by_reader_id(document, paragraph_id: str):
    """
    Resolve p-N using the SAME numbering as document_reader/section_mapper:
    iter_paragraphs_in_document_order (includes table-cell paragraphs from PDF→DOCX).
    """
    number = paragraph_id_to_number(paragraph_id)
    if number is None:
        return None
    for index, paragraph in enumerate(_iter_reader_paragraphs(document), start=1):
        if index == number:
            return paragraph
    return None


def _merge_source_texts(suggestion: dict[str, Any]) -> list[str]:
    original, _ = suggestion_texts(suggestion)
    lines = [line.strip() for line in str(original or "").splitlines() if line.strip()]
    if len(lines) >= 2:
        return lines
    # Single-line multi-sentence merge payloads (period-separated bullets).
    parts = [part.strip() for part in re.split(r"(?<=[.:;])\s+", original) if part.strip()]
    return parts if len(parts) >= 2 else ([original] if original else [])


def ensure_preview_docx_copy(
    source_path: Path,
    output_path: Path,
    *,
    force: bool = False,
) -> Path:
    """Copy the uploaded DOCX wholesale so numbering.xml and numPr are preserved."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    should_copy = force or not output_path.is_file()
    if output_path.is_file() and not should_copy:
        should_copy = preview_numbering_is_corrupt(output_path, source_path)
        if should_copy:
            logger.warning(
                "Regenerating preview DOCX from source because numbering was corrupted (source numPr=%s preview numPr=%s).",
                count_numpr_in_docx(source_path),
                count_numpr_in_docx(output_path),
            )
    if should_copy:
        temp_path = output_path.with_suffix(f"{output_path.suffix}.copytmp")
        shutil.copy2(source_path, temp_path)
        _atomic_replace_file(temp_path, output_path)
    return output_path


def _clean_rewritten_text(text: str) -> str:
    cleaned = str(text or "").strip()
    cleaned = re.sub(r"^Sentence\s+A\s+Rewrite\s*:\s*", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\n\s*Sentence\s+B\s+Rewrite\s*:.*$", "", cleaned, flags=re.IGNORECASE | re.DOTALL)
    return re.sub(r"[ \t]{2,}", " ", cleaned).strip()


def _replace_runs_text_preserving_ppr(paragraph, text: str) -> None:
    """Replace visible text while keeping w:pPr (numPr, style, spacing, indentation)."""
    runs = list(paragraph.runs)
    if runs:
        runs[0].text = text
        for run in runs[1:]:
            run.text = ""
        return
    paragraph.add_run(text)


def _clone_paragraph_after(reference_paragraph, text: str):
    """Insert a new paragraph after reference, cloning its pPr so numbering is preserved."""
    from docx.text.paragraph import Paragraph

    new_p = copy.deepcopy(reference_paragraph._p)
    for child in list(new_p):
        if child.tag != qn("w:pPr"):
            new_p.remove(child)
    reference_paragraph._p.addnext(new_p)
    new_paragraph = Paragraph(new_p, reference_paragraph._parent)
    if text:
        new_paragraph.add_run(text)
    return new_paragraph


def _delete_paragraph(paragraph) -> None:
    element = paragraph._element
    parent = element.getparent()
    if parent is None:
        _replace_runs_text_preserving_ppr(paragraph, "")
        return
    parent.remove(element)
    paragraph._p = paragraph._element = None


def _paragraph_in_table(paragraph) -> bool:
    """True when the paragraph lives inside a table cell (common for PDF→DOCX definitions)."""
    try:
        return bool(paragraph._element.xpath("./ancestor::w:tc"))
    except Exception:
        return False


def _clear_or_delete_paragraph(paragraph) -> str:
    """Remove content without destroying table/row structure.

    Deleting cell paragraphs collapses definition tables and signature layout.
    For table cells we clear text instead; body paragraphs are deleted as before.
    """
    if _paragraph_in_table(paragraph):
        _replace_runs_text_preserving_ppr(paragraph, "")
        return "cleared_table_cell"
    _delete_paragraph(paragraph)
    return "deleted"


def _replace_paragraph_text(paragraph, original_text: str, rewritten_text: str) -> bool:
    current = str(paragraph.text or "")
    rewritten_text = _clean_rewritten_text(rewritten_text)
    if not rewritten_text:
        return False
    if original_text and original_text in current:
        next_text = current.replace(original_text, rewritten_text, 1)
    elif original_text:
        parts = [re.escape(part) for part in str(original_text).split() if part]
        if parts:
            pattern = r"\s+".join(parts)
            try:
                next_text = re.sub(pattern, rewritten_text, current, count=1, flags=re.IGNORECASE)
            except re.error:
                next_text = current
        else:
            next_text = rewritten_text
        if next_text == current:
            next_text = rewritten_text
    else:
        next_text = rewritten_text
    if next_text == current:
        return False
    _replace_runs_text_preserving_ppr(paragraph, next_text)
    return True


def _body_paragraph(document, paragraph_number: int):
    for block_type, index, block in _iter_body_blocks(document):
        if block_type == "paragraph" and index == paragraph_number:
            return block
    legacy_index = paragraph_number - 1
    if legacy_index < 0 or legacy_index >= len(document.paragraphs):
        return None
    return document.paragraphs[legacy_index]


def _paragraph_has_image(paragraph) -> bool:
    return bool(paragraph._element.xpath(".//a:blip"))


def _remove_non_property_children(paragraph) -> None:
    """Remove runs/drawings but keep w:pPr intact."""
    element = paragraph._element
    for child in list(element):
        if child.tag != qn("w:pPr"):
            element.remove(child)


def _replace_paragraph_image(paragraph, image_path: Path) -> None:
    from docx.shared import Inches

    _remove_non_property_children(paragraph)
    paragraph.add_run().add_picture(str(image_path), width=Inches(6.25))


def _apply_image_suggestion_to_docx(document, suggestion: dict[str, Any]) -> list[str]:
    kind = str(suggestion.get("image_issue_kind") or "").strip().lower()
    optimized_path = Path(
        str(
            suggestion.get("optimized_image")
            or (suggestion.get("optimization_result") or {}).get("optimized_image")
            or ((suggestion.get("solution_images") or [{}])[0] or {}).get("path")
            or ""
        )
    )
    if not optimized_path.is_file():
        raise ValueError("Image suggestion is missing a valid optimized image path.")

    target_id = str(suggestion.get("target_paragraph_id") or "").strip()
    merge_ids = [str(item) for item in (suggestion.get("merge_paragraph_ids") or []) if str(item).strip()]
    if target_id and target_id not in merge_ids:
        merge_ids = [target_id] + merge_ids
    if not merge_ids and target_id:
        merge_ids = [target_id]

    changed_ids: list[str] = []
    keep_number = paragraph_id_to_number(merge_ids[0]) if merge_ids else paragraph_id_to_number(target_id)
    if keep_number is None:
        raise ValueError("Image suggestion target paragraph was not found.")

    keep_paragraph = _body_paragraph(document, keep_number)
    if keep_paragraph is None:
        raise ValueError("Image paragraph does not exist in DOCX.")
    _replace_paragraph_image(keep_paragraph, optimized_path)
    changed_ids.append(f"p-{keep_number}")

    if kind == "side_by_side":
        for paragraph_id in merge_ids[1:]:
            number = paragraph_id_to_number(paragraph_id)
            if number is None:
                continue
            paragraph = _body_paragraph(document, number)
            if paragraph is None:
                continue
            if _paragraph_has_image(paragraph):
                _delete_paragraph(paragraph)
                changed_ids.append(f"p-{number}")
    return changed_ids


def apply_suggestion_to_docx(docx_path: Path, suggestion: dict[str, Any]) -> list[str]:
    """Mutate the working DOCX in place while preserving pPr/numPr."""
    from docx import Document

    action = str(suggestion.get("action") or "").strip()
    apply_mode = suggestion_apply_mode(suggestion)
    if (
        action in IMAGE_ACTIONS
        or str(suggestion.get("category") or "").strip().lower() == "image"
        or apply_mode == "replace_image"
        or str(suggestion.get("issue_type") or "") == "image_detection"
    ):
        document = Document(str(docx_path))
        changed = _apply_image_suggestion_to_docx(document, suggestion)
        _save_document_atomic(document, docx_path)
        return changed

    original_text, optimized_text = suggestion_texts(suggestion)
    target_paragraph_id = str(suggestion.get("target_paragraph_id") or suggestion.get("paragraph_id") or "").strip()
    target_number = paragraph_id_to_number(target_paragraph_id)
    changed_ids: list[str] = []

    document = Document(str(docx_path))

    if action == "delete_paragraph" or apply_mode == "delete":
        if target_number is None:
            raise ValueError("delete_paragraph requires target_paragraph_id.")
        paragraph = _body_paragraph(document, target_number)
        if paragraph is None:
            raise ValueError("Target paragraph not found in DOCX.")
        _delete_paragraph(paragraph)
        changed_ids.append(target_paragraph_id)
    elif action == "add_paragraph":
        if target_number is None:
            reference = document.paragraphs[-1] if document.paragraphs else None
        else:
            reference = _body_paragraph(document, min(target_number, len(document.paragraphs)))
        if reference is None:
            paragraph = document.add_paragraph(_clean_rewritten_text(optimized_text))
        else:
            paragraph = _clone_paragraph_after(reference, _clean_rewritten_text(optimized_text))
        changed_ids.append(target_paragraph_id or f"p-{len(document.paragraphs)}")
    elif action in {"edit_sentence", "standardize_terminology", "improve_gxp_language", "replace_text"} or apply_mode in {
        "replace_paragraph",
        "replace_text",
        "replace_block",
    }:
        if apply_mode == "replace_block":
            merge_ids = [str(item) for item in (suggestion.get("merge_paragraph_ids") or []) if str(item).strip()]
            if target_paragraph_id and target_paragraph_id not in merge_ids:
                merge_ids = [target_paragraph_id] + merge_ids
            numbers = sorted(
                {paragraph_id_to_number(item) for item in merge_ids if paragraph_id_to_number(item) is not None}
            )
            if not numbers:
                raise ValueError("replace_block requires target paragraph ids.")
            parts = [part.strip() for part in re.split(r"\n{2,}", optimized_text) if part.strip()]
            keep_number = numbers[0]
            keep_paragraph = _paragraph_by_reader_id(document, f"p-{keep_number}") or _body_paragraph(
                document, keep_number
            )
            if keep_paragraph is None:
                raise ValueError("Target paragraph not found in DOCX.")
            _replace_runs_text_preserving_ppr(keep_paragraph, _clean_rewritten_text(parts[0] if parts else optimized_text))
            changed_ids.append(f"p-{keep_number}")
            if len(parts) >= len(numbers):
                for offset, number in enumerate(numbers):
                    paragraph = _paragraph_by_reader_id(document, f"p-{number}") or _body_paragraph(document, number)
                    if paragraph is not None:
                        _replace_runs_text_preserving_ppr(paragraph, _clean_rewritten_text(parts[offset]))
                        changed_ids.append(f"p-{number}")
            # When rewrite is a single consolidated block for multiple ids, delete siblings in place.
            if len(parts) < len(numbers) and len(numbers) >= 2:
                sibling_paras = []
                for number in numbers[1:]:
                    paragraph = _paragraph_by_reader_id(document, f"p-{number}")
                    if paragraph is not None:
                        sibling_paras.append((number, paragraph))
                for number, paragraph in sibling_paras:
                    _clear_or_delete_paragraph(paragraph)
                    changed_ids.append(f"p-{number}")
                suggestion["apply_diagnostics"] = {
                    "source_paragraph_ids": [f"p-{n}" for n in numbers],
                    "removed_paragraph_count": len(sibling_paras),
                    "resolve_method": "replace_block_consolidate",
                }
        elif target_number is None:
            raise ValueError(f"{action} requires target_paragraph_id.")
        else:
            paragraph = _paragraph_by_reader_id(document, target_paragraph_id) or _body_paragraph(document, target_number)
            if paragraph is None:
                raise ValueError("Target paragraph not found in DOCX.")
            if not _replace_paragraph_text(paragraph, original_text, optimized_text):
                _replace_runs_text_preserving_ppr(paragraph, _clean_rewritten_text(optimized_text))
            changed_ids.append(target_paragraph_id)
    elif action == "merge_paragraphs" or apply_mode == "merge":
        changed_ids, merge_diag = _apply_merge_in_place(document, suggestion)
        suggestion["apply_diagnostics"] = merge_diag
        _save_document_atomic(document, docx_path)
        logger.info(
            "Applied suggestion %s to DOCX (merge in-place); changed=%s diagnostics=%s",
            suggestion.get("suggestion_id"),
            changed_ids,
            merge_diag,
        )
        return changed_ids
    elif action == "split_paragraph":
        if target_number is None:
            raise ValueError("split_paragraph requires target_paragraph_id.")
        paragraph = _paragraph_by_reader_id(document, target_paragraph_id) or _body_paragraph(document, target_number)
        if paragraph is None:
            raise ValueError("Target paragraph not found in DOCX.")
        parts = [part.strip() for part in re.split(r"\n{2,}", optimized_text) if part.strip()]
        if len(parts) < 2:
            parts = [part.strip() for part in re.split(r"(?<=[.!?])\s+", optimized_text) if part.strip()]
        if len(parts) < 2:
            raise ValueError("split_paragraph requires optimized_text with at least two parts.")
        _replace_runs_text_preserving_ppr(paragraph, parts[0])
        changed_ids.append(target_paragraph_id)
        reference = paragraph
        for part in parts[1:]:
            reference = _clone_paragraph_after(reference, part)
            changed_ids.append(f"p-{target_number + len(changed_ids) - 1}")
    else:
        raise ValueError(f"Unsupported suggestion action '{action}'.")

    _save_document_atomic(document, docx_path)
    logger.info("Applied suggestion %s to DOCX (%s); changed=%s", suggestion.get("suggestion_id"), action, changed_ids)
    return changed_ids
