"""Logical content blocks for checklist operations (section / subsection / paragraph)."""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

_HEADING_STYLE_RE = re.compile(r"heading\s*(\d+)", re.IGNORECASE)

# Checklist categories mapped to block scope
SECTION_LEVEL_ISSUE_TYPES = frozenset(
    {
        "formatting_inefficiency",
        "section_level_duplication",
        "flow_breaks",
    }
)

MERGE_ISSUE_TYPES = frozenset(
    {
        "merge_content",
        "semantic_redundancy",
        "repeated_definitions",
    }
)

SUBSECTION_REWRITE_ISSUE_TYPES = frozenset(
    {
        "verbosity_wordiness",
        "over_explanation",
        "low_information_density",
        "passive_voice_overuse",
        "irrelevant_content",
    }
)

SPLIT_ISSUE_TYPES = frozenset({"structural_misfit"})

# PDF→DOCX often yields one giant section; never merge dozens of paragraphs.
MAX_MERGE_PARAGRAPHS = 12


def _issue_text_matched_paragraphs(section: dict[str, Any], issue: dict[str, Any]) -> list[dict[str, Any]]:
    """Match checklist original_text lines to section paragraphs (preferred merge scope)."""
    issue_text = str(issue.get("original_text") or "").strip()
    if not issue_text:
        return []
    lines = [line.strip() for line in issue_text.splitlines() if line.strip()]
    if len(lines) < 2:
        lines = [part.strip() for part in re.split(r"(?<=[.:;])\s+", issue_text) if part.strip()]
    if len(lines) < 2:
        return []

    def _norm(value: str) -> str:
        text = re.sub(r"\s+", " ", str(value or "")).strip().lower()
        return re.sub(r"^(?:[a-z]\.|[0-9]+(?:\.[0-9]+)*\.|[ivxlcdm]+\.)\s+", "", text, flags=re.IGNORECASE)

    needles = [_norm(line) for line in lines if _norm(line)]
    remaining = list(needles)
    matched: list[dict[str, Any]] = []
    for paragraph in _paragraph_models(section):
        if not remaining or not is_body_paragraph(paragraph):
            continue
        key = _norm(str(paragraph.get("text") or ""))
        if not key:
            continue
        for idx, needle in enumerate(remaining):
            if key == needle or (len(needle) > 12 and (needle[:80] in key or key[:80] in needle)):
                matched.append(paragraph)
                remaining.pop(idx)
                break
        if len(matched) >= MAX_MERGE_PARAGRAPHS:
            break
    return matched


@dataclass(frozen=True)
class ContentBlock:
    """A logical block of contiguous paragraphs targeted by one checklist operation."""

    block_id: str
    scope: str  # section | subsection | paragraph
    heading: str
    paragraph_ids: list[str]
    paragraph_numbers: list[int]
    texts: list[str]
    original_text: str

    @property
    def is_multi_paragraph(self) -> bool:
        return len(self.paragraph_ids) > 1


def heading_level_from_entry(entry: dict[str, Any]) -> int:
    """Heading level from Word style / outline / PDF font hierarchy."""
    style_name = str(entry.get("style_name") or "").strip().lower()
    style_match = _HEADING_STYLE_RE.search(style_name)
    if style_match:
        return max(1, min(6, int(style_match.group(1))))

    outline = entry.get("outline_level")
    if outline is not None:
        try:
            return max(1, min(6, int(outline) + 1))
        except (TypeError, ValueError):
            pass

    stored = entry.get("heading_level")
    if stored is not None:
        try:
            value = int(stored)
            if value > 0:
                return max(1, min(6, value))
        except (TypeError, ValueError):
            pass

    if entry.get("is_heading"):
        # PDF/manuscript readers mark titles without Word "Heading N" styles.
        return 1
    return 0


def is_top_level_heading_entry(entry: dict[str, Any]) -> bool:
    """True for section boundaries (H1). Nested H2+ stay inside the parent section."""
    if not is_heading_entry(entry):
        return False
    return heading_level_from_entry(entry) <= 1


def is_heading_entry(entry: dict[str, Any]) -> bool:
    if str(entry.get("block_type") or "").strip().lower() == "image":
        return False
    if entry.get("is_heading"):
        return True
    return heading_level_from_entry(entry) > 0


def is_body_paragraph(entry: dict[str, Any]) -> bool:
    block_type = str(entry.get("block_type") or "text").strip().lower() or "text"
    if block_type == "image":
        return False
    if is_heading_entry(entry):
        return False
    return bool(str(entry.get("text") or "").strip())


def _paragraph_models(section: dict[str, Any]) -> list[dict[str, Any]]:
    return list(section.get("paragraphs") or [])


def _make_block(
    *,
    scope: str,
    heading: str,
    paragraphs: list[dict[str, Any]],
    block_suffix: str,
) -> ContentBlock | None:
    ids: list[str] = []
    numbers: list[int] = []
    texts: list[str] = []
    for paragraph in paragraphs:
        paragraph_id = str(paragraph.get("paragraph_id") or "").strip()
        if not paragraph_id:
            continue
        text = str(paragraph.get("text") or "").strip()
        if not text and str(paragraph.get("block_type") or "text") != "image":
            continue
        ids.append(paragraph_id)
        numbers.append(int(paragraph.get("paragraph_number", 0) or 0))
        texts.append(text)
    if not ids:
        return None
    return ContentBlock(
        block_id=f"block-{scope}-{block_suffix}",
        scope=scope,
        heading=heading,
        paragraph_ids=ids,
        paragraph_numbers=numbers,
        texts=texts,
        original_text="\n\n".join(texts),
    )


def section_block_id(scope: str, suffix: str) -> str:
    return f"block-{scope}-{suffix}"


def build_subsection_blocks(section: dict[str, Any]) -> list[ContentBlock]:
    """Split a section into subsection blocks separated by Word headings."""
    section_id = str(section.get("section_id") or "section")
    paragraphs = _paragraph_models(section)
    if not paragraphs:
        return []

    blocks: list[ContentBlock] = []
    current_heading = str(section.get("heading") or "")
    current_body: list[dict[str, Any]] = []
    subsection_index = 0

    def flush_body() -> None:
        nonlocal subsection_index, current_body
        if not current_body:
            return
        block = _make_block(
            scope="subsection",
            heading=current_heading,
            paragraphs=current_body,
            block_suffix=f"{section_id}-{subsection_index:03d}",
        )
        if block is not None:
            blocks.append(block)
            subsection_index += 1
        current_body = []

    for paragraph in paragraphs:
        if is_heading_entry(paragraph):
            flush_body()
            current_heading = str(paragraph.get("text") or current_heading).strip()
            continue
        if str(paragraph.get("block_type") or "text") == "image":
            flush_body()
            block = _make_block(
                scope="paragraph",
                heading=current_heading,
                paragraphs=[paragraph],
                block_suffix=f"{section_id}-img-{subsection_index:03d}",
            )
            if block is not None:
                blocks.append(block)
                subsection_index += 1
            continue
        current_body.append(paragraph)

    flush_body()
    return blocks


def build_section_body_block(section: dict[str, Any]) -> ContentBlock | None:
    """All non-heading body paragraphs in a section (images preserved separately)."""
    section_id = str(section.get("section_id") or "section")
    body = [p for p in _paragraph_models(section) if is_body_paragraph(p)]
    return _make_block(
        scope="section",
        heading=str(section.get("heading") or ""),
        paragraphs=body,
        block_suffix=section_id,
    )


def _subsection_block_for_paragraph(section: dict[str, Any], paragraph_id: str) -> ContentBlock | None:
    for block in build_subsection_blocks(section):
        if paragraph_id in block.paragraph_ids:
            return block
    return None


def _limited_merge_run(
    run: list[dict[str, Any]],
    target_paragraph_id: str,
    bullet_count: int,
) -> list[dict[str, Any]]:
    """Restrict merge scope to the bullet run detected by the analyzer."""
    if not run:
        return []
    if bullet_count < 2:
        return run
    if len(run) <= bullet_count:
        return run
    anchor_index = next(
        (index for index, paragraph in enumerate(run) if str(paragraph.get("paragraph_id") or "") == target_paragraph_id),
        0,
    )
    start = max(0, min(anchor_index, len(run) - bullet_count))
    return run[start : start + bullet_count]


def _contiguous_body_run(
    section: dict[str, Any],
    anchor_paragraph_id: str,
) -> list[dict[str, Any]]:
    """Contiguous non-heading body paragraphs in document order containing the anchor."""
    paragraphs = _paragraph_models(section)
    anchor_index = next(
        (i for i, p in enumerate(paragraphs) if str(p.get("paragraph_id")) == anchor_paragraph_id),
        None,
    )
    if anchor_index is None:
        return []

    def is_break(paragraph: dict[str, Any]) -> bool:
        return is_heading_entry(paragraph) or str(paragraph.get("block_type") or "") == "image"

    start = anchor_index
    while start > 0 and not is_break(paragraphs[start - 1]):
        if is_body_paragraph(paragraphs[start - 1]):
            start -= 1
        else:
            break

    end = anchor_index
    while end + 1 < len(paragraphs) and not is_break(paragraphs[end + 1]):
        if is_body_paragraph(paragraphs[end + 1]):
            end += 1
        else:
            break

    return [p for p in paragraphs[start : end + 1] if is_body_paragraph(p)]


def _parse_number_label(label: str) -> list[int]:
    raw = str(label or "").strip()
    if not raw:
        return []
    parts: list[int] = []
    for token in raw.split("."):
        token = token.strip()
        if not token:
            continue
        try:
            parts.append(int(token))
        except ValueError:
            return []
    return parts


def _number_prefix(label: str, depth: int) -> tuple[int, ...]:
    parts = _parse_number_label(label)
    if len(parts) < depth:
        return ()
    return tuple(parts[:depth])


def _number_depth(label: str) -> int:
    return len(_parse_number_label(label))


def _subsection_body_by_numbering(section: dict[str, Any], target_paragraph_id: str) -> list[dict[str, Any]]:
    """Return body paragraphs belonging to the same numbering subsection (e.g. 3.1.*).

    This handles documents where subsection titles like "Quality control:" are NOT Word headings,
    but are numbered via OOXML (3.1) and their children are (3.1.1, 3.1.2, ...).
    """
    paragraphs = _paragraph_models(section)
    anchor = next((p for p in paragraphs if str(p.get("paragraph_id") or "") == target_paragraph_id), None)
    if not anchor:
        return []

    anchor_label = str(anchor.get("number_label") or "").strip()
    if not anchor_label:
        return []

    # For a child like 3.1.1, subsection prefix is (3,1). For a title 3.1, prefix is (3,1).
    subsection_prefix = _number_prefix(anchor_label, 2)
    if not subsection_prefix:
        return []

    # Collect all body paragraphs whose numbering starts with the same subsection prefix and depth >= 3
    # (skip the subsection title itself, typically depth==2).
    collected: list[dict[str, Any]] = []
    in_range = False
    for paragraph in paragraphs:
        label = str(paragraph.get("number_label") or "").strip()
        if not label:
            # Allow unnumbered body lines only if we've already entered the subsection run.
            if in_range and is_body_paragraph(paragraph):
                collected.append(paragraph)
            continue

        prefix2 = _number_prefix(label, 2)
        depth = _number_depth(label)

        if prefix2 == subsection_prefix:
            in_range = True
            if depth >= 3 and is_body_paragraph(paragraph):
                collected.append(paragraph)
            continue

        # When we hit a different subsection at depth 2 (e.g. 3.2), stop.
        if in_range and depth == 2 and prefix2 and prefix2 != subsection_prefix:
            break

        # If we're in range and hit a section-level heading (depth==1) also stop.
        if in_range and depth == 1:
            break

        if in_range and is_heading_entry(paragraph):
            break

    return collected


def resolve_content_block(section: dict[str, Any], issue: dict[str, Any]) -> ContentBlock | None:
    """Resolve the logical content block for a checklist issue."""
    issue_type = str(issue.get("issue_type") or "").strip()
    paragraphs = _paragraph_models(section)
    if not paragraphs:
        return None

    target = _target_paragraph(section, issue)
    target_id = str(target.get("paragraph_id") or "")
    section_id = str(section.get("section_id") or "section")

    if issue_type in SECTION_LEVEL_ISSUE_TYPES:
        return build_section_body_block(section)

    if issue_type in MERGE_ISSUE_TYPES:
        text_matched = _issue_text_matched_paragraphs(section, issue)
        if len(text_matched) >= 2:
            return _make_block(
                scope="subsection",
                heading=str(section.get("heading") or ""),
                paragraphs=text_matched[:MAX_MERGE_PARAGRAPHS],
                block_suffix=f"{section_id}-merge-text",
            )
        bullet_count = int(issue.get("short_bullet_count", 0) or 0)
        if bullet_count < 2:
            bullet_count = min(
                MAX_MERGE_PARAGRAPHS,
                max(2, len([line for line in str(issue.get("original_text") or "").splitlines() if line.strip()])),
            )
        bullet_count = min(bullet_count, MAX_MERGE_PARAGRAPHS)
        if bullet_count >= 2:
            run = _limited_merge_run(_contiguous_body_run(section, target_id), target_id, bullet_count)
            if len(run) >= 2:
                return _make_block(
                    scope="subsection",
                    heading=str(section.get("heading") or ""),
                    paragraphs=run[:MAX_MERGE_PARAGRAPHS],
                    block_suffix=f"{section_id}-merge-run",
                )
        numbered_body = _subsection_body_by_numbering(section, target_id)
        if len(numbered_body) >= 2:
            numbered_body = _limited_merge_run(numbered_body, target_id, bullet_count or MAX_MERGE_PARAGRAPHS)
            return _make_block(
                scope="subsection",
                heading=str(section.get("heading") or ""),
                paragraphs=numbered_body[:MAX_MERGE_PARAGRAPHS],
                block_suffix=f"{section_id}-merge-num",
            )
        run = _limited_merge_run(_contiguous_body_run(section, target_id), target_id, MAX_MERGE_PARAGRAPHS)
        if len(run) >= 2:
            return _make_block(
                scope="subsection",
                heading=str(section.get("heading") or ""),
                paragraphs=run[:MAX_MERGE_PARAGRAPHS],
                block_suffix=f"{section_id}-merge-run",
            )
        if run:
            return _make_block(
                scope="paragraph",
                heading=str(section.get("heading") or ""),
                paragraphs=run[:1],
                block_suffix=f"{section_id}-merge-one",
            )
        return None

    if issue_type in SPLIT_ISSUE_TYPES:
        if target_id:
            run = _contiguous_body_run(section, target_id)
            paragraphs_for_block = run or ([target] if target else [])
            return _make_block(
                scope="paragraph",
                heading=str(section.get("heading") or ""),
                paragraphs=paragraphs_for_block,
                block_suffix=f"{section_id}-split",
            )
        return None

    # Clarity / verbosity rewrites: only the targeted paragraph (never the whole subsection).
    if issue_type in SUBSECTION_REWRITE_ISSUE_TYPES:
        if target and str(target.get("text") or "").strip():
            return _make_block(
                scope="paragraph",
                heading=str(section.get("heading") or ""),
                paragraphs=[target],
                block_suffix=f"{section_id}-rewrite-one",
            )
        return None

    return None


def _target_paragraph(section: dict[str, Any], issue: dict[str, Any]) -> dict[str, Any]:
    paragraph_number = int(issue.get("paragraph_number", 0) or 0)
    paragraphs = _paragraph_models(section)
    if paragraph_number:
        match = next(
            (p for p in paragraphs if int(p.get("paragraph_number", 0) or 0) == paragraph_number),
            None,
        )
        if match:
            return match
    return paragraphs[0] if paragraphs else {}


def strategy_for_issue_type(issue_type: str) -> dict[str, str]:
    """Per-category transformation strategy (action + default apply mode)."""
    if issue_type in MERGE_ISSUE_TYPES:
        return {"action": "merge_paragraphs", "apply_mode": "merge", "strategy": "merge_subsection_block"}
    if issue_type == "irrelevant_content":
        return {"action": "delete_paragraph", "apply_mode": "delete", "strategy": "delete_block"}
    if issue_type in SPLIT_ISSUE_TYPES:
        return {"action": "split_paragraph", "apply_mode": "split", "strategy": "split_compound_block"}
    if issue_type in SECTION_LEVEL_ISSUE_TYPES:
        return {"action": "merge_paragraphs", "apply_mode": "merge", "strategy": "section_formatting"}
    if issue_type in {"verbosity_wordiness", "over_explanation", "low_information_density"}:
        return {"action": "replace_text", "apply_mode": "replace_paragraph", "strategy": "improve_clarity_paragraph"}
    if issue_type == "passive_voice_overuse":
        return {"action": "replace_text", "apply_mode": "replace_paragraph", "strategy": "improve_clarity_paragraph"}
    return {"action": "replace_text", "apply_mode": "replace_block", "strategy": "rewrite_block"}
