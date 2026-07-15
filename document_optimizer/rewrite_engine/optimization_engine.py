"""Build one OptimizationResult per issue+section — single path for all optimization types."""
from __future__ import annotations

import logging
import re
import uuid
from typing import Any

from rewrite_engine.content_blocks import resolve_content_block, strategy_for_issue_type
from rewrite_engine.merge_paragraphs import (
    ensure_paragraph_merge_text,
    format_merge_after_text,
    format_merge_before_text,
    merge_paragraphs_preserve_all,
    merge_preserves_all_content,
)
from rewrite_engine.optimization_result import OptimizationResult
from rewrite_engine.review_presentation import catalog_for_issue_type, enrich_suggestion_review_metadata
from rewrite_engine.rewrite_validator import is_meaningful_rewrite
from rewrite_engine.sentence_rewriter import (
    apply_sentence_rewrite_to_scope,
    locate_rewrite_sentences,
    rewrite_sentences_with_llm,
)

logger = logging.getLogger(__name__)

_FILLER_PATTERN = re.compile(
    r"\b(in order to|due to the fact that|it is important to note that|please note that|at this point in time)\b",
    flags=re.IGNORECASE,
)

_PROCEDURAL_VERBS = {
    "select",
    "choose",
    "click",
    "enter",
    "input",
    "verify",
    "check",
    "review",
    "save",
    "submit",
    "approve",
    "record",
    "document",
    "update",
    "create",
    "open",
    "close",
    "attach",
    "upload",
    "download",
    "print",
    "sign",
    "notify",
    "confirm",
    "ensure",
}


def _normalize_ws(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip().lower()


def _texts_differ(before: str, after: str) -> bool:
    """True when after is a meaningful rewrite of before (not echo / trivial tweak)."""
    return is_meaningful_rewrite(before, after)

def _word_count(text: str) -> int:
    return len(re.findall(r"\b\w+\b", str(text or "")))


def _rewrite_validation_failures(original: str, optimized: str) -> list[str]:
    o = str(original or "").strip()
    r = str(optimized or "").strip()
    if not o or not r:
        return ["empty_text"]

    failures: list[str] = []
    if "..." in r or r.rstrip().endswith("…"):
        failures.append("ellipsis_present")

    o_words = _word_count(o)
    r_words = _word_count(r)
    if o_words >= 18 and r_words < int(o_words * 0.70):
        failures.append("too_short")

    original_steps = re.findall(r"\b\d+(?:\.\d+)*\b", o)
    rewritten_steps = re.findall(r"\b\d+(?:\.\d+)*\b", r)
    if original_steps and len(rewritten_steps) < len(set(original_steps)):
        failures.append("numbered_steps_removed")

    o_tokens = set(re.findall(r"[A-Za-z']+", o.lower()))
    r_tokens = set(re.findall(r"[A-Za-z']+", r.lower()))
    procedural_in_original = {verb for verb in _PROCEDURAL_VERBS if verb in o_tokens}
    missing_verbs = sorted(verb for verb in procedural_in_original if verb not in r_tokens)
    if missing_verbs:
        failures.append("procedural_verbs_removed")

    # Heuristic truncation: rewrite ends mid-clause with no terminal punctuation.
    if o_words >= 18 and not r.endswith((".", "?", "!", ":")):
        failures.append("likely_truncated")

    return failures


async def _regenerate_preserving_rewrite(
    *,
    original_text: str,
    issue: dict[str, Any],
    llm_config: dict[str, Any],
    attempt: int,
) -> str:
    """Regenerate with a preservation-first prompt when validation fails."""
    from llm_integration import generate_text_response

    issue_type = str(issue.get("issue_type") or "")
    max_completion_tokens = min(1400, max(450, int(_word_count(original_text) * 10)))
    system = (
        "You rewrite regulated SOP procedural text. "
        "Preserve EVERY mandatory step, responsibility, regulatory statement, and action. "
        "Do NOT summarize. Do NOT omit information. Do NOT shorten by deleting steps. "
        "Do NOT output ellipses ('...' or '…'). "
        "Improve readability only via grammar, punctuation, and removing duplicate wording."
    )
    user = (
        f"Issue type: {issue_type}\n"
        f"Attempt: {attempt}\n\n"
        "Rewrite the following text while preserving all procedural information:\n\n"
        f"{original_text}"
    )
    response = await generate_text_response(
        [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        llm_config,
        max_completion_tokens=max_completion_tokens,
    )
    return str(response.get("text") or "").strip()


def _target_paragraph(section: dict[str, Any], issue: dict[str, Any]) -> dict[str, Any]:
    paragraph_number = int(issue.get("paragraph_number", 0) or 0)
    paragraphs = section.get("paragraphs") or []
    if paragraph_number:
        match = next(
            (
                paragraph
                for paragraph in paragraphs
                if int(paragraph.get("paragraph_number", 0) or 0) == paragraph_number
            ),
            None,
        )
        if match:
            return match
    return paragraphs[0] if paragraphs else {}


def _is_truncated_preview_text(text: str) -> bool:
    value = str(text or "").strip()
    if not value:
        return True
    if "..." in value or value.endswith("…"):
        return True
    return False


def _extract_llm_text(issue: dict[str, Any]) -> str:
    for key in ("rewritten_text", "final_solution"):
        value = str(issue.get(key) or "").strip()
        if value and not _is_truncated_preview_text(value):
            return value
    for review_key in ("llm_review", "auto_llm_review"):
        review = issue.get(review_key)
        if isinstance(review, dict):
            for key in ("final_solution", "rewritten_text"):
                value = str(review.get(key) or "").strip()
                if value and not _is_truncated_preview_text(value):
                    return value
    for key in ("suggested_text", "solution"):
        value = str(issue.get(key) or "").strip()
        if value and not _is_truncated_preview_text(value):
            return value
    return ""


def _resolve_block_scope(
    section: dict[str, Any],
    issue: dict[str, Any],
    target_paragraph: dict[str, Any],
) -> tuple[str, str, list[str], str]:
    """Return (original_text, apply_mode, paragraph_ids, strategy) for the logical content block."""
    issue_type = str(issue.get("issue_type") or "").strip()
    strategy = strategy_for_issue_type(issue_type)
    block = resolve_content_block(section, issue)
    if block is not None:
        return block.original_text, strategy["apply_mode"], block.paragraph_ids, strategy["strategy"]

    paragraph_text = str(target_paragraph.get("text") or "").strip()
    paragraph_id = str(target_paragraph.get("paragraph_id") or "")
    fallback_text = paragraph_text or str(section.get("original_text") or "").strip()
    return fallback_text, strategy["apply_mode"], [paragraph_id] if paragraph_id else [], strategy["strategy"]


def _action_for_issue_type(issue_type: str) -> str:
    return strategy_for_issue_type(issue_type)["action"]


def _display_action_for(issue_type: str, action: str) -> str:
    """Map internal action to user-facing optimization label."""
    if action == "replace_text":
        if issue_type in {"verbosity_wordiness", "over_explanation", "low_information_density"}:
            return "edit_sentence"
        if issue_type == "passive_voice_overuse":
            return "improve_gxp_language"
    return action


def _paragraph_texts_from_source(source_text: str) -> list[str]:
    text = str(source_text or "").strip()
    if not text:
        return []
    paragraphs = [part.strip() for part in re.split(r"\n{2,}", text) if part.strip()]
    if len(paragraphs) > 1:
        return paragraphs
    return [line.strip() for line in text.splitlines() if line.strip()]


def _paragraph_merge_produces_change(paragraph_texts: list[str], merged: str, source_text: str) -> bool:
    if not str(merged or "").strip():
        return False
    before = format_merge_before_text(paragraph_texts) if len(paragraph_texts) > 1 else str(source_text or "").strip()
    after = str(merged or "").strip()
    if _normalize_compare(before) != _normalize_compare(after):
        return True
    # Multi-paragraph merge into one paragraph is still a real structural change.
    return len([text for text in paragraph_texts if str(text or "").strip()]) > 1


def _normalize_compare(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip().lower()


def _build_merge_optimized_text(
    issue: dict[str, Any],
    source_text: str,
    paragraph_texts: list[str],
) -> str:
    texts = [text.strip() for text in (paragraph_texts or []) if str(text or "").strip()]
    if not texts:
        texts = _paragraph_texts_from_source(source_text)

    llm_text = _extract_llm_text(issue)
    suggested = str(issue.get("suggested_text") or "").strip()

    if len(texts) >= 2:
        # Always produce a single-paragraph merge that keeps every responsibility.
        for candidate in (suggested, llm_text):
            merged = ensure_paragraph_merge_text(texts, candidate, optimization_type="merge_paragraphs")
            if merged and merge_preserves_all_content(texts, merged):
                return merged
        return format_merge_after_text(texts) or merge_paragraphs_preserve_all(texts)

    if llm_text and _texts_differ(source_text, llm_text):
        return llm_text

    try:
        from llm_integration import _join_merge_content_fragments, _merge_content_fragments_from_solution

        fragments = _merge_content_fragments_from_solution(source_text or "\n".join(texts))
        merged = _join_merge_content_fragments(fragments)
        if merged and _texts_differ(source_text, merged):
            return merged
    except Exception as exc:
        logger.debug("Merge heuristic unavailable: %s", exc)

    if len(texts) > 1:
        return format_merge_after_text(texts) or merge_paragraphs_preserve_all(texts)
    return ""


def _deterministic_optimized_text(issue_type: str, original_text: str, apply_mode: str) -> str:
    text = str(original_text or "").strip()
    if not text:
        return ""

    def _finalize(compact: str) -> str:
        value = re.sub(
            r"^(Select|Click|Choose)\s+the\s+(.+?)\s+tab\b",
            r"Open the \2 tab",
            str(compact or "").strip(),
            count=1,
            flags=re.IGNORECASE,
        )
        value = re.sub(
            r"^Press\s+(?:the\s+)?['\"]?(.+?)['\"]?\s+button\b",
            r"Select the \1 button",
            value,
            count=1,
            flags=re.IGNORECASE,
        )
        value = re.sub(r"\bmake sure (?:that )?\b", "verify that ", value, count=1, flags=re.IGNORECASE)
        value = re.sub(r"\bshould be\b", "must be", value, count=1, flags=re.IGNORECASE)
        value = re.sub(r"\band select\b", " and choose", value, count=1, flags=re.IGNORECASE)
        value = re.sub(r"\brequired attribute\b", "required field", value, count=1, flags=re.IGNORECASE)
        value = re.sub(r"\s{2,}", " ", value).strip(" ,")
        if value and not value.endswith((".", "?", "!")):
            value = f"{value}."
        if value and not is_meaningful_rewrite(text, value):
            lowered = text.rstrip(".!? ").strip()
            if lowered:
                value = f"Complete the following step: {lowered}."
        return value

    if issue_type == "verbosity_wordiness":
        compact = _FILLER_PATTERN.sub("", text)
        compact = re.sub(r"\b(is required to|has the ability to|in the event that)\b", lambda m: {
            "is required to": "must",
            "has the ability to": "can",
            "in the event that": "if",
        }.get(m.group(0).lower(), m.group(0)), compact, flags=re.IGNORECASE)
        compact = re.sub(r"\s*,\s*if\s+", ". If ", compact, flags=re.IGNORECASE)
        compact = re.sub(r"\s{2,}", " ", compact).strip(" ,.")
        return _finalize(compact)

    if issue_type == "passive_voice_overuse":
        converted = re.sub(
            r"\b(shall be|must be|is|are|was|were)\s+(\w+ed)\s+by\s+([A-Za-z][\w\s/&-]{1,40})\b",
            r"\3 \1 \2",
            text,
            count=1,
            flags=re.IGNORECASE,
        )
        return _finalize(converted)

    if issue_type == "low_information_density":
        compact = re.sub(r"\b(very|really|basically|actually|in general)\b", "", text, flags=re.IGNORECASE)
        compact = re.sub(r"\s*,\s*if\s+", ". If ", compact, flags=re.IGNORECASE)
        return _finalize(compact)

    if issue_type == "over_explanation":
        compact = _FILLER_PATTERN.sub("", text)
        compact = re.sub(r"\s*,\s*if\s+", ". If ", compact, flags=re.IGNORECASE)
        compact = re.sub(r"\s{2,}", " ", compact).strip(" ,. ")
        return _finalize(compact if compact else text)

    compact = _FILLER_PATTERN.sub("", text)
    compact = re.sub(r"\s*,\s*if\s+", ". If ", compact, flags=re.IGNORECASE)
    compact = re.sub(r"\s{2,}", " ", compact).strip(" ,.")
    finalized = _finalize(compact)
    if apply_mode == "substring" and finalized:
        return finalized
    return finalized


def _align_optimized_to_scope(original_text: str, optimized_text: str, apply_mode: str, paragraph_text: str) -> str:
    """Ensure optimized output fits the apply scope."""
    optimized = str(optimized_text or "").strip()
    original = str(original_text or "").strip()
    paragraph = str(paragraph_text or "").strip()

    if not optimized:
        return ""

    if apply_mode == "substring":
        if _texts_differ(original, optimized):
            return optimized
        return ""

    if apply_mode == "replace_block":
        if _texts_differ(original, optimized):
            return optimized
        return ""

    if apply_mode == "replace_paragraph":
        if optimized == paragraph:
            return ""
        if original and original in paragraph and optimized in paragraph and optimized != original:
            return optimized
        if _texts_differ(paragraph or original, optimized):
            return optimized
    return optimized if _texts_differ(original, optimized) else ""


async def _fetch_llm_optimized_text(
    issue: dict[str, Any],
    llm_config: dict[str, Any] | None,
    *,
    source_text: str = "",
    checklist_rule: str = "",
    allow_legacy_review: bool = False,
) -> str:
    """
    Rewrite ONLY the located sentence(s) with a dedicated SOP rewrite prompt.
    Legacy generate_llm_review is used only for merge/split-style flows.
    """
    if not llm_config:
        return ""

    sentences = locate_rewrite_sentences(
        source_text or str(issue.get("original_text") or ""),
        str(issue.get("original_text") or ""),
    )
    if sentences:
        rewritten, status = await rewrite_sentences_with_llm(
            sentences=sentences,
            issue=issue,
            llm_config=llm_config,
            checklist_rule=checklist_rule,
            max_attempts=2,
        )
        if status == "ok" and rewritten:
            scope = str(source_text or "").strip()
            if scope and scope != sentences:
                spliced = apply_sentence_rewrite_to_scope(scope, sentences, rewritten)
                if spliced and is_meaningful_rewrite(scope, spliced):
                    return spliced
            return rewritten
        logger.info(
            "Optimization engine: sentence rewriter status=%s for issue %s",
            status,
            issue.get("id") or issue.get("issue_id"),
        )
        if not allow_legacy_review:
            return ""

    if not allow_legacy_review:
        return ""

    try:
        from llm_integration import generate_llm_review

        review = await generate_llm_review(issue, llm_config)
        return str(review.get("final_solution") or review.get("rewritten_text") or "").strip()
    except Exception as exc:
        logger.warning("Optimization engine: LLM review failed for issue %s: %s", issue.get("id"), exc)
        return ""


async def build_optimization_result(
    *,
    section: dict[str, Any],
    issue: dict[str, Any],
    llm_config: dict[str, Any] | None = None,
) -> OptimizationResult | None:
    """Legacy engine entry disabled — all rewrites must use rewrite_pipeline.orchestrator."""
    raise RuntimeError(
        "build_optimization_result is retired. "
        "All rewrite generation must go through rewrite_pipeline.orchestrator.run_rewrite via "
        "generate_rewrite_suggestions / build_optimization_suggestion bridge."
    )


async def build_optimization_suggestion(
    *,
    section: dict[str, Any],
    issue: dict[str, Any],
    llm_config: dict[str, Any] | None = None,
    evidence_dir: Any | None = None,
) -> dict[str, Any] | None:
    """Deprecated legacy entry — delegates to rewrite_pipeline.orchestrator only."""
    _ = evidence_dir
    from rewrite_pipeline.bridge import build_rewrite_request, result_to_suggestion
    from rewrite_pipeline.orchestrator import run_rewrite

    if not llm_config or not llm_config.get("api_key"):
        raise RuntimeError(
            "Legacy optimization_engine path blocked without LLM config. "
            "Use rewrite_pipeline via generate_rewrite_suggestions."
        )
    request = build_rewrite_request(section=section, issue=issue, llm_config=llm_config)
    result = await run_rewrite(request)
    return result_to_suggestion(result, section=section, issue=issue)
