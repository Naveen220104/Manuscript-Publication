from __future__ import annotations

from typing import Any

from rewrite_engine.rewrite_session import RewriteSession


from rewrite_engine.content_blocks import heading_level_from_entry


def _preview_block_type(paragraph: dict[str, Any]) -> str:
    if heading_level_from_entry(paragraph) > 0:
        return "heading"
    return "paragraph"


def build_preview_blocks(session: RewriteSession) -> list[dict[str, Any]]:
    preview = session.ensure_preview()
    blocks: list[dict[str, Any]] = []
    for paragraph in preview.get("paragraphs") or []:
        block_type = str(paragraph.get("block_type") or "text").strip() or "text"
        text = str(paragraph.get("text") or "").strip()
        if not text and block_type != "image":
            continue
        style_name = str(paragraph.get("style_name") or "")
        if block_type == "image":
            image_path = str(paragraph.get("image_path") or "").strip()
            filename = image_path.split("\\")[-1].split("/")[-1] if image_path else ""
            blocks.append(
                {
                    "type": "image",
                    "paragraph_id": paragraph.get("paragraph_id"),
                    "image_url": f"/optimizer/rewrite/session/{session.session_id}/assets/{filename}" if filename else "",
                    "image_caption": str(paragraph.get("image_caption") or "").strip(),
                    "image_width": float(paragraph.get("image_width", 0.0) or 0.0),
                    "image_height": float(paragraph.get("image_height", 0.0) or 0.0),
                    "image_path": image_path,
                    "style": style_name,
                    "text": text or "[Image]",
                }
            )
        else:
            blocks.append(
                {
                    "type": _preview_block_type(paragraph),
                    "text": text,
                    "style": style_name,
                    "paragraph_id": paragraph.get("paragraph_id"),
                }
            )
    return blocks


def build_original_blocks(session: RewriteSession) -> list[dict[str, Any]]:
    section_by_paragraph: dict[str, str] = {}
    for section in session.section_map:
        for paragraph in section.get("paragraphs", []):
            section_by_paragraph[str(paragraph.get("paragraph_id"))] = str(section.get("section_id"))

    blocks: list[dict[str, Any]] = []
    for paragraph in session.original_document.get("paragraphs") or []:
        block_type = str(paragraph.get("block_type") or "text").strip() or "text"
        text = str(paragraph.get("text") or "").strip()
        if not text and block_type != "image":
            continue
        style_name = str(paragraph.get("style_name") or "")
        paragraph_id = str(paragraph.get("paragraph_id") or "")
        page_number = int(paragraph.get("page_number", 0) or 0)
        if block_type == "image":
            image_path = str(paragraph.get("image_path") or "").strip()
            filename = image_path.split("\\")[-1].split("/")[-1] if image_path else ""
            blocks.append(
                {
                    "type": "image",
                    "paragraph_id": paragraph_id,
                    "image_url": f"/optimizer/rewrite/session/{session.session_id}/assets/{filename}" if filename else "",
                    "image_caption": str(paragraph.get("image_caption") or "").strip(),
                    "image_width": float(paragraph.get("image_width", 0.0) or 0.0),
                    "image_height": float(paragraph.get("image_height", 0.0) or 0.0),
                    "image_path": image_path,
                    "style": style_name,
                    "text": text or "[Image]",
                    "section_id": paragraph.get("section_id") or section_by_paragraph.get(paragraph_id),
                    "page_number": page_number,
                }
            )
        else:
            blocks.append(
                {
                    "type": _preview_block_type(paragraph),
                    "text": text,
                    "style": style_name,
                    "paragraph_id": paragraph_id,
                    "section_id": paragraph.get("section_id") or section_by_paragraph.get(paragraph_id),
                    "page_number": page_number,
                }
            )
    return blocks
