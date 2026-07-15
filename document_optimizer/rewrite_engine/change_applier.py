from __future__ import annotations



import copy

import logging

import re

from typing import Any



from rewrite_engine.optimization_result import suggestion_apply_mode, suggestion_texts



logger = logging.getLogger(__name__)



SUPPORTED_ACTIONS = {
    "delete_paragraph",
    "add_paragraph",
    "edit_sentence",
    "replace_text",
    "merge_paragraphs",
    "split_paragraph",
    "standardize_terminology",
    "improve_gxp_language",
    "crop_image",
    "merge_images_side_by_side",
    "optimize_image",
}

IMAGE_ACTIONS = {
    "crop_image",
    "merge_images_side_by_side",
    "optimize_image",
}


def _paragraph_index(paragraphs: list[dict[str, Any]], paragraph_id: str) -> int | None:
    for index, paragraph in enumerate(paragraphs):
        if str(paragraph.get("paragraph_id")) == paragraph_id:
            return index
    return None


def _strip_list_marker(value: str) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip().lower()
    return re.sub(r"^(?:[a-z]\.|[0-9]+(?:\.[0-9]+)*\.|[ivxlcdm]+\.)\s+", "", text, flags=re.IGNORECASE)


def _apply_substring_or_paragraph(paragraph_text: str, original_text: str, optimized_text: str) -> str:
    if original_text and original_text in paragraph_text:
        return paragraph_text.replace(original_text, optimized_text, 1)
    if optimized_text:
        return optimized_text
    return paragraph_text


def _apply_replace_block(
    paragraphs: list[dict[str, Any]],
    block_ids: list[str],
    optimized_text: str,
) -> None:
    indexes = sorted(
        {idx for idx in (_paragraph_index(paragraphs, paragraph_id) for paragraph_id in block_ids) if idx is not None}
    )
    if not indexes:
        raise ValueError("replace_block requires at least one paragraph id.")

    parts = [part.strip() for part in re.split(r"\n{2,}", optimized_text) if part.strip()]
    if len(parts) >= len(indexes):
        for offset, index in enumerate(indexes):
            paragraphs[index]["text"] = parts[offset]
        return

    paragraphs[indexes[0]]["text"] = parts[0] if parts else optimized_text
    # Do not delete sibling paragraphs when the rewrite is a single consolidated block.


def apply_suggestion(preview_document: dict[str, Any], suggestion: dict[str, Any]) -> dict[str, Any]:
    """Apply a single accepted suggestion to the preview document using stored OptimizationResult text."""
    action = str(suggestion.get("action") or "").strip()
    apply_mode = suggestion_apply_mode(suggestion)
    if (
        action in IMAGE_ACTIONS
        or str(suggestion.get("category") or "").strip().lower() == "image"
        or apply_mode == "replace_image"
        or str(suggestion.get("issue_type") or "") == "image_detection"
    ):
        from rewrite_engine.image_optimizer import apply_image_suggestion

        return apply_image_suggestion(preview_document, suggestion)

    updated = copy.deepcopy(preview_document)
    paragraphs: list[dict[str, Any]] = list(updated.get("paragraphs") or [])
    if action not in SUPPORTED_ACTIONS:
        raise ValueError(f"Unsupported suggestion action '{action}'.")



    original_text, optimized_text = suggestion_texts(suggestion)

    apply_mode = suggestion_apply_mode(suggestion)

    target_paragraph_id = str(suggestion.get("target_paragraph_id") or suggestion.get("paragraph_id") or "")

    target_index = _paragraph_index(paragraphs, target_paragraph_id) if target_paragraph_id else None



    logger.info(

        "Applying suggestion %s action=%s mode=%s original_len=%s optimized_len=%s",

        suggestion.get("suggestion_id"),

        action,

        apply_mode,

        len(original_text),

        len(optimized_text),

    )



    if action == "delete_paragraph" or apply_mode == "delete":

        if target_index is None:

            raise ValueError("delete_paragraph requires target_paragraph_id.")

        paragraphs.pop(target_index)

    elif action == "add_paragraph":

        insert_after = suggestion.get("insertion_position")

        insert_index = len(paragraphs)

        if isinstance(insert_after, int):

            insert_index = min(max(insert_after + 1, 0), len(paragraphs))

        elif target_index is not None:

            insert_index = target_index + 1

        paragraph_id = str(suggestion.get("new_paragraph_id") or f"p-new-{len(paragraphs) + 1}")

        paragraphs.insert(

            insert_index,

            {

                "paragraph_id": paragraph_id,

                "paragraph_number": insert_index + 1,

                "text": optimized_text,

                "style_name": str(suggestion.get("style_name") or "Normal"),

                "is_heading": False,

            },

        )

    elif action in {"edit_sentence", "standardize_terminology", "improve_gxp_language"}:
        if apply_mode == "replace_block":
            block_ids = list(suggestion.get("merge_paragraph_ids") or [])
            if target_paragraph_id and target_paragraph_id not in block_ids:
                block_ids = [target_paragraph_id] + block_ids
            _apply_replace_block(paragraphs, block_ids, optimized_text)
        elif target_index is None:
            raise ValueError(f"{action} requires target_paragraph_id.")
        else:
            paragraph_text = str(paragraphs[target_index].get("text") or "")
            paragraphs[target_index]["text"] = _apply_substring_or_paragraph(
                paragraph_text,
                original_text,
                optimized_text,
            )

    elif action == "replace_text" or apply_mode in {"replace_paragraph", "replace_block"}:
        if apply_mode == "replace_block":
            block_ids = list(suggestion.get("merge_paragraph_ids") or [])
            if target_paragraph_id and target_paragraph_id not in block_ids:
                block_ids = [target_paragraph_id] + block_ids
            _apply_replace_block(paragraphs, block_ids, optimized_text)
        elif target_index is None:
            raise ValueError("replace_text requires target_paragraph_id.")
        else:
            paragraphs[target_index]["text"] = optimized_text

    elif action == "merge_paragraphs" or apply_mode == "merge":
        merge_ids = list(suggestion.get("merge_paragraph_ids") or [])
        if target_paragraph_id:
            merge_ids = [target_paragraph_id] + [item for item in merge_ids if item != target_paragraph_id]

        max_safe = 12
        if len(merge_ids) > max_safe and target_paragraph_id in merge_ids:
            anchor_i = merge_ids.index(target_paragraph_id)
            left = max(0, anchor_i - max_safe // 2)
            merge_ids = merge_ids[left : left + max_safe]
        elif len(merge_ids) > max_safe:
            merge_ids = merge_ids[:max_safe]

        allowed_ids = {str(item) for item in merge_ids if str(item).strip()}
        for item in suggestion.get("section_paragraph_ids") or []:
            value = str(item or "").strip()
            if value:
                allowed_ids.add(value)
        if merge_ids and len(merge_ids) <= max_safe:
            allowed_ids = {str(item) for item in merge_ids if str(item).strip()}

        # Preserve images: never merge/delete paragraphs that represent image blocks.
        merge_ids = [
            paragraph_id
            for paragraph_id in merge_ids
            if (idx := _paragraph_index(paragraphs, paragraph_id)) is not None
            and str(paragraphs[idx].get("block_type") or "text") != "image"
            and not paragraphs[idx].get("is_heading")
        ]

        indexes = sorted(
            {
                idx
                for idx in (_paragraph_index(paragraphs, paragraph_id) for paragraph_id in merge_ids)
                if idx is not None
            }
        )

        # Text-anchor fallback when IDs are incomplete — stay inside allowlist / same section.
        if len(indexes) < 2 and optimized_text:
            original_text = str(
                suggestion.get("original_text")
                or suggestion.get("old_text")
                or suggestion.get("before_text")
                or ""
            ).strip()
            lines = [line.strip() for line in original_text.splitlines() if line.strip()]
            if len(lines) < 2:
                lines = [part.strip() for part in re.split(r"(?<=[.:;])\s+", original_text) if part.strip()]
            found: list[int] = []
            remaining = [_strip_list_marker(line) or re.sub(r"\s+", " ", line).strip().lower() for line in lines]
            for idx, paragraph in enumerate(paragraphs):
                pid = str(paragraph.get("paragraph_id") or "")
                if allowed_ids and pid and pid not in allowed_ids:
                    continue
                if str(paragraph.get("block_type") or "text") == "image" or paragraph.get("is_heading"):
                    continue
                key = _strip_list_marker(str(paragraph.get("text") or "")) or re.sub(
                    r"\s+", " ", str(paragraph.get("text") or "")
                ).strip().lower()
                if not key or not remaining:
                    continue
                for needle_i, needle in enumerate(remaining):
                    if key == needle or (len(needle) > 12 and (needle[:80] in key or key[:80] in needle)):
                        found.append(idx)
                        remaining.pop(needle_i)
                        break
                if len(found) >= max_safe:
                    break
            if len(found) >= 2:
                indexes = sorted(set(found))
                merge_ids = [str(paragraphs[i].get("paragraph_id") or "") for i in indexes]

        # Drop any heading / next-section barriers from the delete set.
        indexes = [
            idx
            for idx in indexes
            if not paragraphs[idx].get("is_heading")
            and str(paragraphs[idx].get("block_type") or "text") != "image"
        ]
        if len(indexes) > max_safe:
            if target_index is not None and target_index in indexes:
                pos = indexes.index(target_index)
                left = max(0, pos - max_safe // 2)
                indexes = indexes[left : left + max_safe]
            else:
                indexes = indexes[:max_safe]

        before_count = len(paragraphs)
        if len(indexes) < 2:
            # True single-paragraph rewrite of inlined bullets.
            if target_index is not None and optimized_text:
                paragraphs[target_index]["text"] = optimized_text
                suggestion["apply_diagnostics"] = {
                    "source_paragraph_ids": merge_ids or [target_paragraph_id],
                    "resolved_count": 1,
                    "removed_paragraph_count": 0,
                    "insertion_index": target_index,
                    "inserted_paragraph_index": target_index,
                    "resulting_paragraph_count": before_count,
                    "resolve_method": "single_replace_fallback",
                    "section_safe": True,
                }
            updated["paragraphs"] = paragraphs
            return updated

        keep_index = indexes[0]
        paragraphs[keep_index]["text"] = optimized_text
        removed = 0
        for index in sorted(indexes[1:], reverse=True):
            paragraphs.pop(index)
            removed += 1
        suggestion["apply_diagnostics"] = {
            "source_paragraph_ids": merge_ids,
            "resolved_count": len(indexes),
            "removed_paragraph_count": removed,
            "insertion_index": keep_index,
            "inserted_paragraph_index": keep_index,
            "resulting_paragraph_count": before_count - removed,
            "resolve_method": "preview_document_ids",
            "section_safe": True,
        }

    elif action == "split_paragraph":

        if target_index is None:

            raise ValueError("split_paragraph requires target_paragraph_id.")

        split_parts = [part.strip() for part in re.split(r"\n{2,}", optimized_text) if part.strip()]

        if len(split_parts) < 2:

            split_parts = [part.strip() for part in re.split(r"(?<=[.!?])\s+", optimized_text) if part.strip()]

        if len(split_parts) < 2:

            raise ValueError("split_paragraph requires optimized_text with at least two parts.")

        original = paragraphs[target_index]

        replacement = []

        for offset, part in enumerate(split_parts):

            replacement.append(

                {

                    "paragraph_id": f"{original.get('paragraph_id')}-split-{offset}",

                    "paragraph_number": int(original.get("paragraph_number", target_index + 1) or (target_index + 1)) + offset,

                    "text": part,

                    "style_name": str(original.get("style_name") or "Normal"),

                    "is_heading": bool(original.get("is_heading")),

                }

            )

        paragraphs[target_index : target_index + 1] = replacement



    for index, paragraph in enumerate(paragraphs, start=1):

        paragraph["paragraph_number"] = index

    updated["paragraphs"] = paragraphs

    logger.debug("Applied suggestion %s (%s)", suggestion.get("suggestion_id"), action)

    return updated

