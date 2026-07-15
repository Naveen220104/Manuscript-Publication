from __future__ import annotations



import logging

import re

from typing import Any



from rewrite_engine.content_blocks import (

    ContentBlock,

    build_section_body_block,

    build_subsection_blocks,

    heading_level_from_entry,

    is_heading_entry,

    is_top_level_heading_entry,

)



logger = logging.getLogger(__name__)


# Chapter titles that must remain H1 even when PDF font/outline heuristics mark them nested.
_CANONICAL_CHAPTER_TITLES = {
    "abstract",
    "summary",
    "executive summary",
    "introduction",
    "background",
    "methods",
    "method",
    "materials and methods",
    "materials & methods",
    "results",
    "findings",
    "discussion",
    "conclusion",
    "conclusions",
    "references",
    "bibliography",
    "acknowledgements",
    "acknowledgments",
    "appendix",
    "appendices",
    "supplementary material",
    "supplementary materials",
    "author contributions",
    "author's contributions",
    "authors contributions",
    "declaration of interests",
    "conflicts of interest",
    "conflict of interest",
    "data sharing",
    "data availability",
    "ethics",
    "ethics approval",
    "research in context",
    "objectives",
    "objective",
    "purpose",
    "scope",
    "limitations",
    "strengths and limitations",
}

# Labels that belong under Abstract/Summary (structured abstracts / PubMed templates).
_ABSTRACT_PARENT_TITLES = {
    "abstract",
    "summary",
    "executive summary",
}

_ABSTRACT_NESTED_TITLES = {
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
}

_DECLARATIONS_PARENT_TITLES = {"declarations", "declaration"}

_DECLARATIONS_NESTED_TITLES = {
    "ethics approval and consent to participate",
    "consent for publication",
    "availability of data and materials",
    "competing interests",
    "funding",
    "author contributions",
    "author's contributions",
    "authors contributions",
    "acknowledgements",
    "acknowledgments",
}


def _normalize_heading_key(value: str) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip().lower().rstrip(":")
    text = text.replace("&", " and ")
    return re.sub(r"\s+", " ", text).strip()


def _nearest_level1_heading(stack: list[tuple[int, str, str]]) -> str:
    for level, _section_id, heading in reversed(stack):
        if level <= 1:
            return heading
    return ""


def _heading_level(entry: dict[str, Any]) -> int:

  return heading_level_from_entry(entry)





def _is_heading_entry(entry: dict[str, Any]) -> bool:

    return is_heading_entry(entry)





def _split_sentences(text: str, paragraph_id: str) -> list[dict[str, str]]:

    normalized = " ".join(str(text or "").split())

    if not normalized:

        return []

    parts = re.split(r"(?<=[.!?])\s+", normalized)

    sentences: list[dict[str, str]] = []

    for index, part in enumerate(parts):

        cleaned = part.strip()

        if not cleaned:

            continue

        sentences.append(

            {

                "sentence_id": f"{paragraph_id}-s-{index}",

                "text": cleaned,

            }

        )

    if not sentences and normalized:

        sentences.append({"sentence_id": f"{paragraph_id}-s-0", "text": normalized})

    return sentences





def _subsection_display_label(
    section: dict[str, Any],
    block: ContentBlock,
    paragraphs_by_id: dict[str, dict[str, Any]],
) -> str:
    section_heading = _normalize_heading_label(str(section.get("heading") or ""))
    for paragraph_id in block.paragraph_ids:
        paragraph = paragraphs_by_id.get(paragraph_id) or {}
        if paragraph.get("is_heading"):
            continue
        text = str(paragraph.get("text") or "").strip()
        if not text:
            continue
        if block_type := str(paragraph.get("block_type") or ""):
            if block_type == "image":
                return str(paragraph.get("image_caption") or "Image").strip() or "Image"
        if _normalize_heading_label(text) != section_heading:
            return text[:120]
        if len(block.paragraph_ids) == 1:
            return text[:120]
    block_heading = str(block.heading or "").strip()
    if block_heading and _normalize_heading_label(block_heading) != section_heading:
        return block_heading[:120]
    return block_heading[:120] or str(section.get("heading") or "Section")[:120]


def _subsection_is_selectable(
    section: dict[str, Any],
    block: ContentBlock,
    paragraphs_by_id: dict[str, dict[str, Any]],
) -> bool:
    if not block.paragraph_ids:
        return False
    section_heading = _normalize_heading_label(str(section.get("heading") or ""))
    body_paragraphs = []
    for paragraph_id in block.paragraph_ids:
        paragraph = paragraphs_by_id.get(paragraph_id) or {}
        if paragraph.get("is_heading"):
            return False
        text = str(paragraph.get("text") or "").strip()
        block_type = str(paragraph.get("block_type") or "text").strip().lower()
        if block_type == "image" or text:
            body_paragraphs.append(paragraph)
    if not body_paragraphs:
        return False
    if len(body_paragraphs) == 1:
        only = body_paragraphs[0]
        only_text = _normalize_heading_label(str(only.get("text") or ""))
        if only_text == section_heading:
            return False
    return True


def _normalize_nav_text(value: str) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip().lower()


def _item_is_image_only(
    paragraph_ids: list[str],
    paragraphs_by_id: dict[str, dict[str, Any]],
) -> bool:
    body = [paragraphs_by_id.get(pid) or {} for pid in paragraph_ids]
    body = [item for item in body if item]
    if not body:
        return False
    return all(str(item.get("block_type") or "text").strip().lower() == "image" for item in body)


def _checklist_target_paragraph_ids(
    sections: list[dict[str, Any]],
    *,
    selected_issues: list[dict[str, Any]] | None = None,
    suggestions: list[dict[str, Any]] | None = None,
    issue_to_sections: dict[str, list[str]] | None = None,
) -> set[str]:
    """Paragraph IDs that belong to selected checklist findings (not whole-section noise)."""
    targets: set[str] = set()
    issues = list(selected_issues or [])
    mapping = issue_to_sections or {}

    for suggestion in suggestions or []:
        if str(suggestion.get("status") or "").strip().lower() == "rejected":
            continue
        target = str(suggestion.get("target_paragraph_id") or suggestion.get("paragraph_id") or "").strip()
        if target:
            targets.add(target)
        for item in suggestion.get("merge_paragraph_ids") or []:
            value = str(item or "").strip()
            if value:
                targets.add(value)

    paragraphs_by_number: dict[int, str] = {}
    paragraphs_by_section: dict[str, list[dict[str, Any]]] = {}
    for section in sections:
        section_id = str(section.get("section_id") or "")
        paragraphs_by_section[section_id] = list(section.get("paragraphs") or [])
        for paragraph in section.get("paragraphs") or []:
            number = int(paragraph.get("paragraph_number", 0) or 0)
            paragraph_id = str(paragraph.get("paragraph_id") or "").strip()
            if number > 0 and paragraph_id:
                paragraphs_by_number[number] = paragraph_id

    for issue in issues:
        issue_id = str(issue.get("id") or issue.get("issue_id") or "").strip()
        paragraph_number = int(issue.get("paragraph_number", 0) or 0)
        if paragraph_number and paragraph_number in paragraphs_by_number:
            targets.add(paragraphs_by_number[paragraph_number])

        evidence = _normalize_nav_text(str(issue.get("original_text") or ""))
        evidence_lines = [
            _normalize_nav_text(line)
            for line in str(issue.get("original_text") or "").splitlines()
            if _normalize_nav_text(line)
        ]
        linked_sections = [str(item) for item in (mapping.get(issue_id) or [])]
        candidate_sections = linked_sections or [str(section.get("section_id") or "") for section in sections]
        for section_id in candidate_sections:
            for paragraph in paragraphs_by_section.get(section_id) or []:
                paragraph_id = str(paragraph.get("paragraph_id") or "").strip()
                if not paragraph_id:
                    continue
                text = _normalize_nav_text(str(paragraph.get("text") or ""))
                if not text:
                    # Image issues can target image blocks by caption/order later.
                    continue
                if evidence and len(evidence) >= 12 and (evidence[:100] in text or text[:100] in evidence):
                    targets.add(paragraph_id)
                    continue
                if any(line and len(line) >= 8 and (line in text or text in line) for line in evidence_lines):
                    targets.add(paragraph_id)

        # Image checklist: include image paragraph ids referenced by the issue.
        if str(issue.get("issue_type") or "") == "image_detection":
            for key in ("paragraph_id", "target_paragraph_id", "image_paragraph_id"):
                value = str(issue.get(key) or "").strip()
                if value:
                    targets.add(value)
            for item in issue.get("paragraph_ids") or issue.get("image_paragraph_ids") or []:
                value = str(item or "").strip()
                if value:
                    targets.add(value)

    return targets


def _paragraph_ids_for_issue(
    issue: dict[str, Any],
    *,
    sections: list[dict[str, Any]],
    issue_to_sections: dict[str, list[str]] | None,
    suggestions: list[dict[str, Any]] | None,
) -> list[str]:
    issue_id = str(issue.get("id") or issue.get("issue_id") or "").strip()
    scoped_suggestions = [
        item
        for item in (suggestions or [])
        if str(item.get("issue_id") or "").strip() == issue_id
    ]
    targets = _checklist_target_paragraph_ids(
        sections,
        selected_issues=[issue],
        suggestions=scoped_suggestions,
        issue_to_sections=issue_to_sections,
    )
    return sorted(targets)


def _primary_section_for_issue(
    issue: dict[str, Any],
    linked_section_ids: list[str],
    *,
    sections_by_id: dict[str, dict[str, Any]],
    suggestions: list[dict[str, Any]] | None,
) -> str:
    issue_id = str(issue.get("id") or issue.get("issue_id") or "").strip()
    paragraph_number = int(issue.get("paragraph_number", 0) or 0)
    if paragraph_number:
        for section_id in linked_section_ids:
            section = sections_by_id.get(section_id) or {}
            for paragraph in section.get("paragraphs") or []:
                if int(paragraph.get("paragraph_number", 0) or 0) == paragraph_number:
                    return section_id

    for suggestion in suggestions or []:
        if str(suggestion.get("issue_id") or "").strip() == issue_id:
            section_id = str(suggestion.get("section_id") or "").strip()
            if section_id in linked_section_ids:
                return section_id

    return linked_section_ids[0] if linked_section_ids else ""


def _checklist_issue_heading(issue: dict[str, Any]) -> str:
    for key in ("category_title", "title", "recommended_action"):
        value = str(issue.get(key) or "").strip()
        if value:
            return value
    issue_type = str(issue.get("issue_type") or "").strip()
    if issue_type:
        return issue_type.replace("_", " ").title()
    return "Checklist item"


def _checklist_item_label(issue: dict[str, Any]) -> str:
    preview = str(issue.get("original_text") or "").strip()
    if preview:
        first = next((line.strip() for line in preview.splitlines() if line.strip()), preview)
        return first[:120]
    return _checklist_issue_heading(issue)


def build_navigation_groups(
    sections: list[dict[str, Any]],
    selected_section_ids: set[str] | list[str] | None = None,
    *,
    selected_issues: list[dict[str, Any]] | None = None,
    suggestions: list[dict[str, Any]] | None = None,
    issue_to_sections: dict[str, list[str]] | None = None,
) -> list[dict[str, Any]]:
    """Build left-panel navigation: exactly one entry per selected checklist item."""
    issues = list(selected_issues or [])
    if not issues:
        return []

    mapping = issue_to_sections or {}
    sections_by_id = {str(section.get("section_id") or ""): section for section in sections}
    groups: list[dict[str, Any]] = []

    for issue in issues:
        issue_id = str(issue.get("id") or issue.get("issue_id") or "").strip()
        if not issue_id:
            continue
        linked = [str(item) for item in (mapping.get(issue_id) or []) if str(item).strip()]
        if not linked:
            continue

        primary_section_id = _primary_section_for_issue(
            issue,
            linked,
            sections_by_id=sections_by_id,
            suggestions=suggestions,
        )
        section = sections_by_id.get(primary_section_id)
        if not section:
            continue

        paragraph_ids = _paragraph_ids_for_issue(
            issue,
            sections=sections,
            issue_to_sections=mapping,
            suggestions=suggestions,
        )
        if str(issue.get("issue_type") or "") == "image_detection" and not paragraph_ids:
            for key in ("paragraph_id", "target_paragraph_id", "image_paragraph_id"):
                value = str(issue.get(key) or "").strip()
                if value:
                    paragraph_ids = [value]
                    break

        item = {
            "item_id": f"checklist-{issue_id}",
            "section_id": primary_section_id,
            "label": _checklist_item_label(issue),
            "paragraph_ids": paragraph_ids,
            "preview_text": str(issue.get("original_text") or "")[:160],
            "is_selectable": True,
            "checklist_linked": True,
            "issue_id": issue_id,
            "issue_type": str(issue.get("issue_type") or ""),
        }
        groups.append(
            {
                "section_id": primary_section_id,
                "heading": _checklist_issue_heading(issue),
                "issue_id": issue_id,
                "document_section_heading": str(section.get("heading") or "Section"),
                "is_selectable": False,
                "items": [item],
            }
        )

    return groups


def classify_running_header_footer(text: str) -> str | None:
    """Return 'header' or 'footer' for running page chrome; otherwise None."""
    raw = re.sub(r"\s+", " ", str(text or "")).strip()
    if not raw:
        return None
    low = raw.lower()
    if re.search(r"\b(medrxiv|biorxiv)\b", low) and ("doi" in low or "preprint" in low):
        return "header"
    if "copyright holder" in low and "preprint" in low:
        return "header"
    # License line often repeats under the preprint banner — treat as footer chrome.
    if re.search(r"\bcc-by-nc\b|\binternational license\b", low) and "doi" not in low:
        return "footer"
    if re.search(r"\bpage\s+\d+\s+of\s+\d+\b", low):
        return "footer"
    if re.match(
        r"^(january|february|march|april|may|june|july|august|september|october|november|december)\s+\d{1,2},?\s+\d{4}\b",
        low,
    ) and re.search(r"\d+\s*/\s*\d+", low):
        return "footer"
    return None


def build_section_map(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Build a hierarchical section map (H1 parents + nested H2+ subsections)."""
    if not entries:
        return []

    # Drop repeating page chrome from the body; do not expose as outline sections.
    body_entries: list[dict[str, Any]] = []
    for entry in entries:
        text = str(entry.get("text") or "").strip()
        if classify_running_header_footer(text):
            continue
        body_entries.append(entry)

    heading_positions = [index for index, entry in enumerate(body_entries) if _is_heading_entry(entry)]
    if not heading_positions:
        heading_positions = [0]
    elif heading_positions[0] > 0:
        # Keep title/author preface before the first mapped heading.
        heading_positions = [0] + heading_positions

    sections: list[dict[str, Any]] = []
    # (heading_level, section_id, normalized_heading)
    stack: list[tuple[int, str, str]] = []
    section_counter = 0

    for section_index, start in enumerate(heading_positions):
        end = heading_positions[section_index + 1] if section_index + 1 < len(heading_positions) else len(body_entries)
        section_entries = body_entries[start:end]
        if not section_entries:
            continue

        heading_entry = section_entries[0] if _is_heading_entry(section_entries[0]) else None
        is_title_page = heading_entry is None and section_index == 0 and start == 0
        normalized = ""
        if is_title_page:
            heading_text = "Title Page"
            level = 1
        else:
            heading_text = str((heading_entry or section_entries[0]).get("text", "") or "").strip()
            level = max(1, _heading_level(heading_entry or section_entries[0]) or 1)
            normalized = _normalize_heading_key(heading_text)
            # Canonical chapter titles default to H1, but keep structured-abstract /
            # Declarations children nested (PubMed templates use Heading 2 for these).
            if normalized in _CANONICAL_CHAPTER_TITLES:
                parent_heading = _nearest_level1_heading(stack)
                if parent_heading in _ABSTRACT_PARENT_TITLES and normalized in _ABSTRACT_NESTED_TITLES:
                    level = max(2, level if level > 1 else 2)
                elif (
                    parent_heading in _DECLARATIONS_PARENT_TITLES
                    and normalized in _DECLARATIONS_NESTED_TITLES
                ):
                    level = max(2, level if level > 1 else 2)
                else:
                    level = 1

        while stack and stack[-1][0] >= level:
            stack.pop()
        parent_id = stack[-1][1] if stack else None
        section_counter += 1
        section_id = f"section-{section_counter:03d}"

        paragraph_models: list[dict[str, Any]] = []
        for offset, entry in enumerate(section_entries):
            global_index = start + offset
            paragraph_number = int(entry.get("paragraph_number", global_index + 1) or (global_index + 1))
            paragraph_id = f"p-{paragraph_number}"
            block_type = str(entry.get("block_type", "") or "text").strip() or "text"
            text = str(entry.get("text", "") or "").strip()
            if not text and block_type != "image":
                continue
            is_heading = _is_heading_entry(entry)
            # Synthetic Title Page section has no heading row — keep all as body.
            if is_title_page:
                is_heading = False
            sentences = [] if block_type == "image" else _split_sentences(text, paragraph_id)
            def _safe_int(value: Any, default: int = -1) -> int:
                if value is None or value == "":
                    return default
                try:
                    return int(value)
                except (TypeError, ValueError):
                    return default

            paragraph_models.append(
                {
                    "paragraph_id": paragraph_id,
                    "paragraph_number": paragraph_number,
                    "text": text,
                    "style_name": str(entry.get("style_name", "") or ""),
                    "outline_level": entry.get("outline_level"),
                    "number_label": str(entry.get("number_label", "") or ""),
                    "is_heading": is_heading,
                    "is_selectable": not is_heading,
                    "heading_level": _heading_level(entry) if is_heading else 0,
                    "block_type": block_type,
                    "image_path": str(entry.get("image_path", "") or ""),
                    "image_caption": str(entry.get("image_caption", "") or ""),
                    "image_width": float(entry.get("image_width", 0.0) or 0.0),
                    "image_height": float(entry.get("image_height", 0.0) or 0.0),
                    "image_order": int(entry.get("image_order", 0) or 0),
                    "sentence_ids": [item["sentence_id"] for item in sentences],
                    "sentences": sentences,
                    "page_number": int(entry.get("page_number", 0) or 0),
                    "in_table": bool(entry.get("in_table")),
                    "table_index": _safe_int(entry.get("table_index"), -1),
                    "row_index": _safe_int(entry.get("row_index"), -1),
                    "cell_index": _safe_int(entry.get("cell_index"), -1),
                }
            )

        if not paragraph_models:
            continue

        section_payload = {
            "section_id": section_id,
            "heading": heading_text or f"Section {section_counter}",
            "parent_id": parent_id,
            "heading_level": level,
            "source": "manuscript",
            "start_paragraph": paragraph_models[0]["paragraph_number"],
            "end_paragraph": paragraph_models[-1]["paragraph_number"],
            "original_text": "\n\n".join(item["text"] for item in paragraph_models),
            "paragraph_ids": [item["paragraph_id"] for item in paragraph_models],
            "paragraphs": paragraph_models,
        }
        paragraphs_by_id = {str(item["paragraph_id"]): item for item in paragraph_models}
        subsection_models: list[dict[str, Any]] = []
        for block in build_subsection_blocks(section_payload):
            if not _subsection_is_selectable(section_payload, block, paragraphs_by_id):
                continue
            subsection_models.append(
                {
                    "block_id": block.block_id,
                    "heading": block.heading,
                    "scope": block.scope,
                    "paragraph_ids": block.paragraph_ids,
                    "original_text": block.original_text,
                    "display_label": _subsection_display_label(section_payload, block, paragraphs_by_id),
                    "is_selectable": True,
                }
            )
        section_payload["subsections"] = subsection_models
        sections.append(section_payload)
        # Title Page must never parent Abstract/Introduction/… — do not push it onto the stack.
        if not is_title_page:
            stack.append((level, section_id, normalized or _normalize_heading_key(heading_text)))

    logger.info("Built section map with %s sections from %s entries", len(sections), len(entries))
    return sections




def _normalize_heading_label(value: str) -> str:
    return re.sub(r"\s+", " ", str(value or "").strip().lower())


def _heading_labels_match(left: str, right: str) -> bool:
    left_norm = _normalize_heading_label(left)
    right_norm = _normalize_heading_label(right)
    if not left_norm or not right_norm:
        return False
    if left_norm == right_norm:
        return True
    if left_norm in right_norm or right_norm in left_norm:
        return True
    left_plain = re.sub(r"^\d+(?:\.\d+)*\s+", "", left_norm)
    right_plain = re.sub(r"^\d+(?:\.\d+)*\s+", "", right_norm)
    return bool(left_plain and right_plain and (left_plain == right_plain or left_plain in right_plain or right_plain in left_plain))


def _section_for_paragraph_number(sections: list[dict[str, Any]], paragraph_number: int) -> str | None:
    if paragraph_number <= 0:
        return None
    for section in sections:
        numbers = [
            int(paragraph.get("paragraph_number", 0) or 0)
            for paragraph in section.get("paragraphs", [])
            if int(paragraph.get("paragraph_number", 0) or 0) > 0
        ]
        if numbers and min(numbers) <= paragraph_number <= max(numbers):
            return str(section["section_id"])
    return None


def map_issues_to_sections(
    sections: list[dict[str, Any]],
    issues: list[dict[str, Any]],
) -> dict[str, list[str]]:
    """Map checklist issue ids to section ids."""
    issue_to_sections: dict[str, list[str]] = {}
    section_by_paragraph: dict[int, str] = {}
    for section in sections:
        for paragraph in section.get("paragraphs", []):
            section_by_paragraph[int(paragraph.get("paragraph_number", 0) or 0)] = str(section["section_id"])

    for issue in issues:
        issue_id = str(issue.get("id") or issue.get("issue_id") or "")
        if not issue_id:
            continue
        matched: list[str] = []
        paragraph_number = int(issue.get("paragraph_number", 0) or 0)

        if paragraph_number and paragraph_number in section_by_paragraph:
            matched.append(section_by_paragraph[paragraph_number])
        elif paragraph_number:
            fallback = _section_for_paragraph_number(sections, paragraph_number)
            if fallback:
                matched.append(fallback)

        section_context = issue.get("section_context") or {}
        current_section = str(section_context.get("current_section", "") or "").strip()
        section_path = str(section_context.get("section_path", "") or "").strip()
        heading_candidates = [current_section]
        if section_path:
            heading_candidates.extend(part.strip() for part in section_path.split(">") if part.strip())

        for candidate in heading_candidates:
            if not candidate:
                continue
            for section in sections:
                if _heading_labels_match(str(section.get("heading", "") or ""), candidate):
                    matched.append(str(section["section_id"]))

        evidence = _normalize_heading_label(str(issue.get("original_text") or ""))
        if evidence and len(evidence) > 12:
            for section in sections:
                for paragraph in section.get("paragraphs", []):
                    paragraph_text = _normalize_heading_label(str(paragraph.get("text") or ""))
                    if not paragraph_text:
                        continue
                    if evidence[:120] in paragraph_text or paragraph_text[:120] in evidence:
                        matched.append(str(section["section_id"]))
                        break
                if matched:
                    break

        # Last resort: attach unmapped issues to the first body section so checklist
        # actions still appear in the workspace instead of silently vanishing.
        if not matched and sections:
            body = next(
                (
                    section
                    for section in sections
                    if any(
                        str(paragraph.get("text") or "").strip()
                        for paragraph in section.get("paragraphs") or []
                    )
                ),
                sections[0],
            )
            matched.append(str(body.get("section_id") or ""))
            logger.warning(
                "Checklist issue %s could not be precisely mapped; attached to section %s",
                issue_id,
                body.get("section_id"),
            )

        if matched:
            issue_to_sections[issue_id] = sorted(set(item for item in matched if item))
        else:
            logger.warning("Could not map checklist issue %s to a document section", issue_id)

    return issue_to_sections

