"""Checklist-linked review presentation for rewrite suggestions."""
from __future__ import annotations

import re
from difflib import SequenceMatcher
from typing import Any

# Maps analyzer issue types to reviewer-facing checklist metadata.
CHECKLIST_CATALOG: dict[str, dict[str, str]] = {
    "verbosity_wordiness": {
        "category": "Sentence Optimization",
        "optimization_type": "Sentence Simplification",
        "rule": "Remove redundant wording.",
        "reason": "Repeated or filler wording detected; rewritten for clarity.",
    },
    "over_explanation": {
        "category": "Sentence Optimization",
        "optimization_type": "Sentence Simplification",
        "rule": "Remove over-explanation.",
        "reason": "Unnecessary explanatory wording removed for improved clarity.",
    },
    "low_information_density": {
        "category": "Sentence Optimization",
        "optimization_type": "Sentence Densification",
        "rule": "Increase information density.",
        "reason": "Low-value wording detected; condensed while preserving meaning.",
    },
    "passive_voice_overuse": {
        "category": "GxP Language",
        "optimization_type": "Passive → Active Voice",
        "rule": "Prefer active instructional voice.",
        "reason": "Instruction rewritten from passive to active voice for clarity.",
    },
    "semantic_redundancy": {
        "category": "Content Consolidation",
        "optimization_type": "Redundancy Removal",
        "rule": "Merge semantically redundant statements.",
        "reason": "Overlapping statements detected; consolidated into one clear instruction.",
    },
    "repeated_definitions": {
        "category": "Content Consolidation",
        "optimization_type": "Definition Consolidation",
        "rule": "Remove repeated definitions.",
        "reason": "Repeated definition detected; retained a single authoritative statement.",
    },
    "merge_content": {
        "category": "Content Consolidation",
        "optimization_type": "Paragraph Merge",
        "rule": "Merge related procedural content.",
        "reason": "Related steps were fragmented; merged for continuous procedure flow.",
    },
    "section_level_duplication": {
        "category": "Structure",
        "optimization_type": "Section Deduplication",
        "rule": "Remove duplicated section content.",
        "reason": "Duplicated section content detected and consolidated.",
    },
    "structural_misfit": {
        "category": "Structure",
        "optimization_type": "Structural Clarification",
        "rule": "Convert misfit structure into clearer form.",
        "reason": "Content structure did not match procedural intent; rewritten for fit.",
    },
    "irrelevant_content": {
        "category": "Relevance",
        "optimization_type": "Irrelevant Content Removal",
        "rule": "Remove content outside procedure scope.",
        "reason": "Content appears unrelated to the procedure and is proposed for removal.",
    },
    "flow_breaks": {
        "category": "Flow",
        "optimization_type": "Flow Repair",
        "rule": "Repair broken procedural flow.",
        "reason": "Broken narrative flow detected; rewritten for sequential clarity.",
    },
    "formatting_inefficiency": {
        "category": "Formatting",
        "optimization_type": "Spacing Tightening",
        "rule": "Reduce excess blank space / line spacing.",
        "reason": "Excess spacing detected; tightened for denser document layout.",
    },
    "table_padding": {
        "category": "Formatting",
        "optimization_type": "Table Padding Reduction",
        "rule": "Tighten table cell padding.",
        "reason": "Excess table padding detected; tightened for readability.",
    },
    "image_detection": {
        "category": "Images",
        "optimization_type": "Image Optimization",
        "rule": "Optimize blank or redundant image workspace.",
        "reason": "Image workspace can be cropped or merged for a cleaner layout.",
    },
}


_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9\"'])")
_WORD_SPLIT = re.compile(r"(\s+|[^\w\s]+)", re.UNICODE)


def catalog_for_issue_type(issue_type: str) -> dict[str, str]:
    key = str(issue_type or "").strip()
    if key in CHECKLIST_CATALOG:
        return dict(CHECKLIST_CATALOG[key])
    label = key.replace("_", " ").strip().title() or "Document Optimization"
    return {
        "category": label,
        "optimization_type": label,
        "rule": f"Apply {label.lower()} checklist rule.",
        "reason": f"Checklist rule triggered for {label.lower()}.",
    }


def split_sentences(text: str) -> list[str]:
    value = re.sub(r"\s+", " ", str(text or "")).strip()
    if not value:
        return []
    parts = _SENTENCE_SPLIT.split(value)
    return [part.strip() for part in parts if part.strip()]


def extract_changed_sentences(before: str, after: str) -> tuple[str, str, str]:
    """Return (display_before, display_after, matched_sentence) for changed sentences only."""
    before_sentences = split_sentences(before)
    after_sentences = split_sentences(after)
    if not before_sentences and not after_sentences:
        return str(before or "").strip(), str(after or "").strip(), ""

    if len(before_sentences) == 1 and len(after_sentences) <= 1:
        matched = before_sentences[0] if before_sentences else ""
        return str(before or "").strip(), str(after or "").strip(), matched

    matcher = SequenceMatcher(a=before_sentences, b=after_sentences, autojunk=False)
    before_changed: list[str] = []
    after_changed: list[str] = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        before_changed.extend(before_sentences[i1:i2])
        after_changed.extend(after_sentences[j1:j2])

    display_before = " ".join(before_changed).strip() or str(before or "").strip()
    display_after = " ".join(after_changed).strip() or str(after or "").strip()
    matched = before_changed[0] if before_changed else (before_sentences[0] if before_sentences else "")
    return display_before, display_after, matched


def build_word_diff(before: str, after: str) -> list[dict[str, str]]:
    """Word-level diff tokens: equal | insert | delete | replace."""
    before_tokens = [token for token in _WORD_SPLIT.split(str(before or "")) if token != ""]
    after_tokens = [token for token in _WORD_SPLIT.split(str(after or "")) if token != ""]
    if not before_tokens and not after_tokens:
        return []
    matcher = SequenceMatcher(a=before_tokens, b=after_tokens, autojunk=False)
    tokens: list[dict[str, str]] = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            text = "".join(before_tokens[i1:i2])
            if text:
                tokens.append({"op": "equal", "text": text})
        elif tag == "insert":
            text = "".join(after_tokens[j1:j2])
            if text:
                tokens.append({"op": "insert", "text": text})
        elif tag == "delete":
            text = "".join(before_tokens[i1:i2])
            if text:
                tokens.append({"op": "delete", "text": text})
        elif tag == "replace":
            deleted = "".join(before_tokens[i1:i2])
            inserted = "".join(after_tokens[j1:j2])
            if deleted:
                tokens.append({"op": "delete", "text": deleted})
            if inserted:
                tokens.append({"op": "insert", "text": inserted})
            # Also mark a combined replace span for yellow highlighting preference.
            if deleted and inserted:
                tokens.append({"op": "replace", "before": deleted, "after": inserted, "text": inserted})
    # Drop trailing synthetic replace markers that duplicate insert/delete pairs for UI simplicity:
    cleaned: list[dict[str, str]] = []
    for token in tokens:
        if token.get("op") == "replace":
            continue
        cleaned.append({"op": str(token["op"]), "text": str(token.get("text") or "")})
    return cleaned


def _subsection_label(section: dict[str, Any], paragraph_id: str) -> str:
    for subsection in section.get("subsections") or []:
        ids = [str(item) for item in subsection.get("paragraph_ids") or []]
        if paragraph_id and paragraph_id in ids:
            return str(
                subsection.get("display_label")
                or subsection.get("heading")
                or subsection.get("original_text")
                or ""
            ).strip()
    return ""


def _paragraph_index_in_section(section: dict[str, Any], paragraph_id: str) -> int:
    body_index = 0
    for paragraph in section.get("paragraphs") or []:
        if paragraph.get("is_heading"):
            continue
        body_index += 1
        if str(paragraph.get("paragraph_id") or "") == paragraph_id:
            return body_index
    return 0


def _page_for_paragraph(section: dict[str, Any], paragraph_id: str, issue: dict[str, Any] | None = None) -> int:
    issue = issue or {}
    page = int(issue.get("page_number", 0) or 0)
    if page > 0:
        return page
    for paragraph in section.get("paragraphs") or []:
        if str(paragraph.get("paragraph_id") or "") == paragraph_id:
            return int(paragraph.get("page_number", 0) or 0)
    return 0


def enrich_suggestion_review_metadata(
    suggestion: dict[str, Any],
    *,
    section: dict[str, Any] | None = None,
    issue: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Attach checklist-linked review fields used by the interactive popup."""
    payload = dict(suggestion or {})
    issue = issue or {}
    section = section or {}
    issue_type = str(payload.get("issue_type") or issue.get("issue_type") or "").strip()
    catalog = catalog_for_issue_type(issue_type)

    category = str(
        issue.get("category_title")
        or issue.get("checklist_category")
        or issue.get("title")
        or catalog["category"]
    ).strip()
    rule = str(
        issue.get("recommended_action")
        or issue.get("checklist_rule")
        or issue.get("rule")
        or catalog["rule"]
    ).strip()
    optimization_type = str(
        payload.get("optimization_type") or catalog["optimization_type"]
    ).strip()
    reason = str(
        payload.get("reason")
        or issue.get("reason")
        or issue.get("recommended_action")
        or catalog["reason"]
    ).strip()

    before = str(
        payload.get("original_text")
        or payload.get("old_text")
        or payload.get("before_text")
        or ""
    ).strip()
    after = str(
        payload.get("optimized_text")
        or payload.get("new_text")
        or payload.get("after_text")
        or ""
    ).strip()
    embedded = payload.get("optimization_result")
    if isinstance(embedded, dict):
        before = str(embedded.get("original_text") or before).strip()
        after = str(embedded.get("optimized_text") or after).strip()

    display_before, display_after, matched_sentence = extract_changed_sentences(before, after)
    action_name = str(payload.get("action") or "").strip()
    # Paragraph merge must show the full PDF-style list vs one merged paragraph.
    if action_name == "merge_paragraphs" or str(payload.get("apply_mode") or "") == "merge":
        display_before = before
        display_after = after
        matched_sentence = next(
            (line.strip() for line in before.splitlines() if line.strip()),
            "",
        ) or (split_sentences(before)[0] if split_sentences(before) else before[:160])
    if action_name == "delete_paragraph":
        display_before = before
        display_after = "(Content proposed for removal)"
        matched_sentence = matched_sentence or (split_sentences(before)[0] if split_sentences(before) else before[:160])

    paragraph_id = str(
        payload.get("target_paragraph_id") or payload.get("paragraph_id") or issue.get("paragraph_id") or ""
    ).strip()
    paragraph_number = 0
    for paragraph in section.get("paragraphs") or []:
        if str(paragraph.get("paragraph_id") or "") == paragraph_id:
            paragraph_number = int(paragraph.get("paragraph_number", 0) or 0)
            break
    if not paragraph_number:
        paragraph_number = int(issue.get("paragraph_number", 0) or 0)

    location = {
        "section": str(payload.get("section_title") or section.get("heading") or "").strip(),
        "subsection": _subsection_label(section, paragraph_id),
        "page": _page_for_paragraph(section, paragraph_id, issue),
        "paragraph": _paragraph_index_in_section(section, paragraph_id) or paragraph_number,
        "paragraph_id": paragraph_id,
        "paragraph_number": paragraph_number,
    }

    payload.update(
        {
            "optimization_type": optimization_type,
            "checklist_category": category,
            "checklist_rule": rule,
            "triggered_checklist": f"{category} → {rule}",
            "reason": reason,
            "rewrite_reason": reason,
            "original_text": before,
            "rewritten_text": after,
            "location": location,
            "display_before": display_before,
            "display_after": display_after,
            "matched_sentence": matched_sentence,
            "diff_tokens": build_word_diff(display_before, display_after),
            "review_ready": True,
        }
    )
    # Keep action for apply logic, but expose a human label for toolbars.
    payload["action_label"] = optimization_type
    return payload
