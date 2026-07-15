"""Apply accepted rewrite suggestions onto the PDF document model."""
from __future__ import annotations

import logging
import re
from typing import Any

from rewrite_engine.pdf_review.model import PdfBlock, PdfDocumentModel
from rewrite_engine.optimization_result import suggestion_apply_mode, suggestion_texts

logger = logging.getLogger(__name__)


def _norm(value: str) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip().lower()
    return re.sub(r"^(?:[a-z]\.|[0-9]+(?:\.[0-9]+)*\.|[ivxlcdm]+\.)\s+", "", text, flags=re.IGNORECASE)


def apply_suggestion_to_model(model: PdfDocumentModel, suggestion: dict[str, Any]) -> PdfDocumentModel:
    """Mutate the logical model in place (reflow happens at render time)."""
    action = str(suggestion.get("action") or "").strip()
    apply_mode = suggestion_apply_mode(suggestion)
    original, optimized = suggestion_texts(suggestion)
    optimized = re.sub(r"\s+", " ", str(optimized or "")).strip()
    if not optimized and action not in {"delete_paragraph"}:
        return model

    if action == "merge_paragraphs" or apply_mode == "merge":
        return _apply_merge(model, suggestion, optimized)
    if action == "delete_paragraph" or apply_mode == "delete":
        return _apply_delete(model, suggestion, original)
    if action == "split_paragraph":
        return _apply_split(model, suggestion, optimized)
    # Default: replace / edit sentence / terminology
    return _apply_replace(model, suggestion, original, optimized)


def apply_accepted_changes(model: PdfDocumentModel, accepted: list[dict[str, Any]]) -> PdfDocumentModel:
    working = model
    for suggestion in accepted or []:
        try:
            working = apply_suggestion_to_model(working, suggestion)
        except Exception:
            logger.exception(
                "PDF review model apply failed for suggestion %s",
                suggestion.get("suggestion_id"),
            )
    return working


def _find_block_indexes(model: PdfDocumentModel, suggestion: dict[str, Any], original: str) -> list[int]:
    merge_ids = [str(item) for item in (suggestion.get("merge_paragraph_ids") or []) if str(item).strip()]
    target = str(suggestion.get("target_paragraph_id") or suggestion.get("paragraph_id") or "").strip()
    wanted = set(merge_ids)
    if target:
        wanted.add(target)

    by_id: list[int] = []
    for index, block in enumerate(model.blocks):
        if block.block_id in wanted or block.meta.get("paragraph_id") in wanted:
            by_id.append(index)
    if len(by_id) >= 1:
        return by_id

    lines = [line.strip() for line in str(original or "").splitlines() if line.strip()]
    if len(lines) < 2 and original:
        lines = [part.strip() for part in re.split(r"(?<=[.:;])\s+", original) if part.strip()] or [original]
    needles = [_norm(line) for line in lines if _norm(line)]
    remaining = list(needles)
    found: list[int] = []
    for index, block in enumerate(model.blocks):
        if block.block_type in {"image"}:
            continue
        key = _norm(block.text)
        if block.block_type == "table":
            key = _norm(block.text)
        if not key or not remaining:
            continue
        for needle_i, needle in enumerate(remaining):
            if key == needle or (len(needle) > 12 and (needle[:80] in key or key[:80] in needle)):
                found.append(index)
                remaining.pop(needle_i)
                break
        if len(found) >= 12:
            break
    return found


def _apply_replace(
    model: PdfDocumentModel,
    suggestion: dict[str, Any],
    original: str,
    optimized: str,
) -> PdfDocumentModel:
    indexes = _find_block_indexes(model, suggestion, original)
    if not indexes:
        # Append as new paragraph near end rather than inventing coordinates.
        model.blocks.append(
            PdfBlock(
                block_id=f"pdf-b-new-{len(model.blocks)+1}",
                block_type="paragraph",
                text=optimized,
                meta={"from_suggestion": suggestion.get("suggestion_id")},
            )
        )
        return model

    target = model.blocks[indexes[0]]
    if target.block_type == "table":
        _replace_in_table(target, original, optimized)
    else:
        if original and original in target.text:
            target.text = target.text.replace(original, optimized, 1)
        else:
            target.text = optimized
        target.meta["rewritten"] = True
    return model


def _replace_in_table(block: PdfBlock, original: str, optimized: str) -> None:
    needle = _norm(original)
    for row in block.table_rows:
        for cell in row:
            key = _norm(cell.text)
            if not key:
                continue
            if key == needle or (len(needle) > 12 and (needle[:80] in key or key[:80] in needle)):
                cell.text = optimized
                return
            if original and original in cell.text:
                cell.text = cell.text.replace(original, optimized, 1)
                return
    # Fallback: first non-empty cell
    for row in block.table_rows:
        for cell in row:
            if cell.text.strip():
                cell.text = optimized
                return


def _apply_merge(model: PdfDocumentModel, suggestion: dict[str, Any], optimized: str) -> PdfDocumentModel:
    original, _ = suggestion_texts(suggestion)
    indexes = sorted(set(_find_block_indexes(model, suggestion, original)))
    if not indexes:
        return _apply_replace(model, suggestion, original, optimized)
    keep = indexes[0]
    keep_block = model.blocks[keep]
    if keep_block.block_type == "table":
        _replace_in_table(keep_block, original, optimized)
        # Clear other matched cells/rows text if they share the same table only when indexes point elsewhere
        for index in indexes[1:]:
            block = model.blocks[index]
            if block.block_type == "table" and block is not keep_block:
                continue
            if block.block_type != "table":
                block.text = ""
                block.meta["merged_away"] = True
    else:
        keep_block.text = optimized
        keep_block.meta["rewritten"] = True
        for index in reversed(indexes[1:]):
            # Drop empty/merged sibling blocks so render has no blank gaps.
            del model.blocks[index]
    # Remove emptied non-table blocks
    model.blocks = [
        block
        for block in model.blocks
        if block.block_type in {"image", "table", "heading"} or str(block.text or "").strip()
    ]
    return model


def _apply_delete(model: PdfDocumentModel, suggestion: dict[str, Any], original: str) -> PdfDocumentModel:
    indexes = _find_block_indexes(model, suggestion, original)
    for index in sorted(indexes, reverse=True):
        block = model.blocks[index]
        if block.block_type == "table":
            continue
        del model.blocks[index]
    return model


def _apply_split(model: PdfDocumentModel, suggestion: dict[str, Any], optimized: str) -> PdfDocumentModel:
    parts = [part.strip() for part in re.split(r"\n{2,}", optimized) if part.strip()]
    if len(parts) < 2:
        parts = [part.strip() for part in re.split(r"(?<=[.!?])\s+", optimized) if part.strip()]
    if len(parts) < 2:
        return _apply_replace(model, suggestion, "", optimized)
    original, _ = suggestion_texts(suggestion)
    indexes = _find_block_indexes(model, suggestion, original)
    if not indexes:
        return model
    target_index = indexes[0]
    target = model.blocks[target_index]
    target.text = parts[0]
    target.meta["rewritten"] = True
    insert_at = target_index + 1
    for offset, part in enumerate(parts[1:], start=1):
        model.blocks.insert(
            insert_at,
            PdfBlock(
                block_id=f"{target.block_id}-split-{offset}",
                block_type=target.block_type if target.block_type != "heading" else "paragraph",
                text=part,
                level=target.level,
                font_size=target.font_size,
                page_hint=target.page_hint,
                meta={"from_split": suggestion.get("suggestion_id")},
            ),
        )
        insert_at += 1
    return model
