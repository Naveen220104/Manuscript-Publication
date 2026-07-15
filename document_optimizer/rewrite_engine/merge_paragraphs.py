"""Paragraph-level merge helpers — preserve all content, remove duplicate wording only."""
from __future__ import annotations

import logging
import re
from typing import Any

logger = logging.getLogger(__name__)

_MICRO_POINT_MERGE_KINDS = frozenset(
    {
        "combine_lettered_points",
        "combine_roman_points",
        "combine_bullets",
        "combine_action_statements",
        "combine_bullet_points",
    }
)

_MERGE_STOPWORDS = frozenset(
    {
        "a", "an", "and", "as", "at", "be", "by", "for", "from", "in", "into", "is", "it",
        "of", "on", "or", "shall", "the", "then", "to", "with", "that", "this", "are", "was",
    }
)

MIN_PRESERVATION_RATIO = 0.85


def _word_count(text: str) -> int:
    return len(re.findall(r"\b\w+\b", str(text or "")))


def _normalize_ws(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip().lower()


def _meaningful_tokens(text: str) -> set[str]:
    return {
        token.lower()
        for token in re.findall(r"[A-Za-z0-9']+", str(text or ""))
        if len(token) > 2 and token.lower() not in _MERGE_STOPWORDS
    }


def is_paragraph_level_merge_issue(
    issue: dict[str, Any],
    paragraph_texts: list[str] | None = None,
) -> bool:
    """True when merging must preserve every source fragment.

    Short action/bullet runs still require full preservation — merge means join
    into one paragraph, never drop responsibilities or lines.
    """
    texts = [str(text or "").strip() for text in (paragraph_texts or []) if str(text or "").strip()]
    if not texts:
        original = str(issue.get("original_text") or "")
        texts = [line.strip() for line in original.splitlines() if line.strip()]
        if len(texts) <= 1 and original:
            texts = [segment.strip() for segment in re.split(r"\n{2,}", original) if segment.strip()]

    # Any multi-fragment merge is content-preserving (paragraph-level rules).
    if len(texts) >= 2:
        return True

    kind = str(issue.get("merge_content_kind") or "").strip()
    # Single-blob micro merges still go through compact join helpers.
    return kind not in _MICRO_POINT_MERGE_KINDS and bool(texts)


def merge_paragraphs_preserve_all(paragraph_texts: list[str]) -> str:
    """Join paragraphs into one block; drop only exact duplicate paragraphs/sentences."""
    unique_paragraphs: list[str] = []
    seen_paragraphs: set[str] = set()
    for text in paragraph_texts:
        cleaned = str(text or "").strip()
        if not cleaned:
            continue
        key = _normalize_ws(cleaned)
        if key in seen_paragraphs:
            continue
        seen_paragraphs.add(key)
        unique_paragraphs.append(cleaned)

    if not unique_paragraphs:
        return ""
    if len(unique_paragraphs) == 1:
        return _dedupe_consecutive_sentences(unique_paragraphs[0])

    merged = " ".join(unique_paragraphs)
    merged = _dedupe_consecutive_sentences(merged)
    return re.sub(r"\s+", " ", merged).strip()


_LEADING_LIST_MARKER = re.compile(
    r"^(?:[-*•]+\s+|\(?[A-Za-z0-9]+\)\s+|[A-Za-z0-9]+[.)]\s+|\d+\s+)"
)


def _strip_leading_list_marker(text: str) -> str:
    return _LEADING_LIST_MARKER.sub("", str(text or "").strip()).strip()


def format_merge_before_text(
    paragraph_texts: list[str],
    number_labels: list[str] | None = None,
) -> str:
    """Format BEFORE exactly like the PDF list: one numbered line per responsibility."""
    lines: list[str] = []
    labels = list(number_labels or [])
    for index, raw in enumerate(paragraph_texts):
        text = str(raw or "").strip()
        if not text:
            continue
        if _LEADING_LIST_MARKER.match(text):
            lines.append(text)
            continue
        label = str(labels[index] if index < len(labels) else "").strip()
        if label:
            prefix = label if re.search(r"[.)]$", label) else f"{label}."
            lines.append(f"{prefix} {_strip_leading_list_marker(text)}")
        else:
            lines.append(f"{len(lines) + 1}. {_strip_leading_list_marker(text)}")
    return "\n".join(lines).strip()


def format_merge_after_text(paragraph_texts: list[str]) -> str:
    """Merge into one concise paragraph — visibly different from the numbered BEFORE list."""
    points: list[str] = []
    seen: set[str] = set()
    for raw in paragraph_texts:
        point = _strip_leading_list_marker(str(raw or "")).strip().rstrip(".;")
        if not point:
            continue
        key = _normalize_ws(point)
        if key in seen:
            continue
        seen.add(key)
        points.append(point)
    if not points:
        return ""
    if len(points) == 1:
        return f"{points[0]}."
    if len(points) == 2:
        return f"{points[0]}; and {points[1]}."
    return f"{'; '.join(points[:-1])}; and {points[-1]}."


def _dedupe_consecutive_sentences(text: str) -> str:
    sentences = [part.strip() for part in re.split(r"(?<=[.!?])\s+", str(text or "").strip()) if part.strip()]
    if len(sentences) <= 1:
        return str(text or "").strip()

    deduped: list[str] = []
    seen: set[str] = set()
    for sentence in sentences:
        key = _normalize_ws(sentence)
        if key in seen:
            continue
        seen.add(key)
        deduped.append(sentence)
    return " ".join(deduped).strip()


def content_preservation_ratio(source: str, candidate: str) -> float:
    source_tokens = _meaningful_tokens(source)
    if not source_tokens:
        return 1.0
    candidate_tokens = _meaningful_tokens(candidate)
    if not candidate_tokens:
        return 0.0
    overlap = len(source_tokens & candidate_tokens)
    return overlap / len(source_tokens)


def merge_preserves_all_content(
    source_paragraphs: list[str],
    candidate: str,
    *,
    min_ratio: float = MIN_PRESERVATION_RATIO,
) -> bool:
    combined = "\n".join(str(text or "").strip() for text in source_paragraphs if str(text or "").strip())
    ratio = content_preservation_ratio(combined, candidate)
    logger.debug(
        "Merge preservation check: ratio=%.2f min=%.2f source_words=%s candidate_words=%s",
        ratio,
        min_ratio,
        _word_count(combined),
        _word_count(candidate),
    )
    return ratio >= min_ratio


def ensure_paragraph_merge_text(
    source_paragraphs: list[str],
    candidate: str,
    *,
    optimization_type: str = "merge_paragraphs",
) -> str:
    """Return candidate when it preserves content; otherwise fall back to full join."""
    cleaned_candidate = str(candidate or "").strip()
    preferred = format_merge_after_text(source_paragraphs)
    if cleaned_candidate and merge_preserves_all_content(source_paragraphs, cleaned_candidate):
        # Prefer a true single-paragraph merge over a candidate that still looks like the list.
        candidate_lines = [line.strip() for line in cleaned_candidate.splitlines() if line.strip()]
        if len(candidate_lines) <= 1 and preferred:
            logger.info(
                "%s: using optimized text (preservation ratio OK, %s words -> %s words)",
                optimization_type,
                _word_count("\n".join(source_paragraphs)),
                _word_count(cleaned_candidate),
            )
            return cleaned_candidate

    fallback = preferred or merge_paragraphs_preserve_all(source_paragraphs)
    logger.warning(
        "%s: optimized text failed preservation check or was not a single paragraph; using full merge (%s -> %s words)",
        optimization_type,
        _word_count("\n".join(source_paragraphs)),
        _word_count(fallback),
    )
    return fallback
