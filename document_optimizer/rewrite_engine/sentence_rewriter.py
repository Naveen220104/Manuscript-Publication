"""Sentence-scoped LLM rewrite for pharmaceutical SOP content."""
from __future__ import annotations

import logging
import re
from typing import Any

from rewrite_engine.rewrite_validator import classify_rewrite, is_meaningful_rewrite

logger = logging.getLogger(__name__)

_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9\"'])")
_NO_CHANGE_MARKERS = re.compile(r"^\s*NO_CHANGE\s*$", re.IGNORECASE)

REWRITE_SYSTEM_PROMPT = (
    "You are rewriting pharmaceutical SOP content.\n\n"
    "Rewrite the following sentence to improve:\n"
    "- clarity\n"
    "- readability\n"
    "- grammar\n"
    "- SOP compliance\n"
    "- conciseness\n"
    "- active voice where appropriate\n\n"
    "Requirements:\n"
    "- Preserve the original meaning.\n"
    "- Do not remove regulatory information.\n"
    "- Do not invent new facts.\n"
    "- Keep terminology consistent.\n"
    "- Produce a genuinely improved version.\n"
    "- If no improvement is possible, explicitly respond with NO_CHANGE.\n\n"
    "Return ONLY the rewritten sentence."
)

STRONGER_SYSTEM_PROMPT = (
    "You are rewriting pharmaceutical SOP content for a regulated GxP document review.\n\n"
    "The previous attempt was rejected because it was identical or nearly identical to the original.\n"
    "You MUST produce a visibly improved rewrite that changes wording, structure, or voice "
    "while preserving meaning and all regulatory / procedural facts.\n\n"
    "Improve clarity, readability, grammar, SOP compliance, conciseness, and active voice.\n"
    "Do not invent facts. Do not remove numbered steps, responsibilities, or regulatory statements.\n"
    "If truly no improvement is possible, respond with exactly NO_CHANGE.\n\n"
    "Return ONLY the rewritten sentence."
)


def split_sentences(text: str) -> list[str]:
    value = re.sub(r"\s+", " ", str(text or "")).strip()
    if not value:
        return []
    parts = _SENTENCE_SPLIT.split(value)
    return [part.strip() for part in parts if part.strip()]


def locate_rewrite_sentences(paragraph: str, flagged_text: str = "") -> str:
    """
    Locate the exact sentence(s) to rewrite.
    Prefer the flagged checklist span; otherwise the containing sentence(s) in the paragraph.
    """
    paragraph = re.sub(r"\s+", " ", str(paragraph or "")).strip()
    flagged = re.sub(r"\s+", " ", str(flagged_text or "")).strip()

    if flagged and (not paragraph or flagged == paragraph):
        return flagged

    if flagged and paragraph:
        # Exact / case-insensitive containment → return flagged span (may be multi-sentence).
        if flagged.lower() in paragraph.lower():
            sentences = split_sentences(paragraph)
            matched = [s for s in sentences if flagged.lower() in s.lower() or s.lower() in flagged.lower()]
            if matched:
                return " ".join(matched)
            return flagged
        # Fuzzy: pick best overlapping sentence.
        sentences = split_sentences(paragraph)
        flagged_tokens = set(re.findall(r"[a-z0-9]+", flagged.lower()))
        best = ""
        best_score = 0
        for sentence in sentences:
            tokens = set(re.findall(r"[a-z0-9]+", sentence.lower()))
            score = len(flagged_tokens & tokens)
            if score > best_score:
                best_score = score
                best = sentence
        if best and best_score >= max(2, len(flagged_tokens) // 3):
            return best
        return flagged

    sentences = split_sentences(paragraph)
    if len(sentences) == 1:
        return sentences[0]
    return paragraph


def _clean_llm_rewrite(text: str) -> str:
    value = str(text or "").strip()
    if not value:
        return ""
    # Strip common wrappers / labels the model may still emit.
    value = re.sub(r"^(rewritten\s*sentence|rewrite|after|output)\s*:\s*", "", value, flags=re.IGNORECASE)
    value = value.strip().strip('"').strip("'").strip()
    if _NO_CHANGE_MARKERS.match(value):
        return "NO_CHANGE"
    # If model returned JSON-ish, try to peel a single line.
    if value.startswith("{") and "NO_CHANGE" in value.upper():
        return "NO_CHANGE"
    return value


async def rewrite_sentences_with_llm(
    *,
    sentences: str,
    issue: dict[str, Any] | None = None,
    llm_config: dict[str, Any] | None = None,
    checklist_rule: str = "",
    max_attempts: int = 2,
) -> tuple[str, str]:
    """
    Rewrite ONLY the provided sentence(s).

    Returns (rewritten_text, status) where status is:
      ok | NO_CHANGE | NO_MEANINGFUL_REWRITE | LLM_UNAVAILABLE
    """
    source = re.sub(r"\s+", " ", str(sentences or "")).strip()
    if not source:
        return "", "NO_CHANGE"
    if not llm_config:
        return "", "LLM_UNAVAILABLE"

    issue = issue or {}
    issue_type = str(issue.get("issue_type") or "").strip()
    rule = checklist_rule or str(issue.get("recommended_action") or issue.get("checklist_rule") or "").strip()

    from llm_integration import generate_text_response

    last_status = "NO_CHANGE"
    for attempt in range(1, max_attempts + 1):
        system = REWRITE_SYSTEM_PROMPT if attempt == 1 else STRONGER_SYSTEM_PROMPT
        user_parts = [
            f"Checklist rule: {rule}" if rule else "",
            f"Optimization focus: {issue_type.replace('_', ' ')}" if issue_type else "",
            "",
            "Sentence(s) to rewrite:",
            source,
        ]
        user = "\n".join(part for part in user_parts if part is not None).strip()
        try:
            response = await generate_text_response(
                [
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
                llm_config,
                max_completion_tokens=min(800, max(180, len(source.split()) * 8)),
            )
            rewritten = _clean_llm_rewrite(str(response.get("text") or ""))
        except Exception as exc:
            logger.warning(
                "Sentence rewriter: LLM failed attempt=%s issue=%s error=%s",
                attempt,
                issue.get("id") or issue.get("issue_id"),
                exc,
            )
            last_status = "LLM_UNAVAILABLE"
            continue

        status = classify_rewrite(source, rewritten)
        last_status = status
        if status == "ok":
            logger.info(
                "Sentence rewriter: meaningful rewrite attempt=%s issue=%s",
                attempt,
                issue.get("id") or issue.get("issue_id"),
            )
            return rewritten, "ok"
        logger.info(
            "Sentence rewriter: rejected attempt=%s status=%s issue=%s",
            attempt,
            status,
            issue.get("id") or issue.get("issue_id"),
        )

    return "", last_status


def apply_sentence_rewrite_to_scope(scope_text: str, original_sentence: str, rewritten_sentence: str) -> str:
    """Replace the rewritten sentence inside a larger paragraph/block when needed."""
    scope = str(scope_text or "")
    original = str(original_sentence or "").strip()
    rewritten = str(rewritten_sentence or "").strip()
    if not original or not rewritten:
        return rewritten
    if not scope or scope.strip() == original:
        return rewritten
    if original in scope:
        return scope.replace(original, rewritten, 1)
    # Case-insensitive single replacement.
    match = re.search(re.escape(original), scope, flags=re.IGNORECASE)
    if match:
        return scope[: match.start()] + rewritten + scope[match.end() :]
    if is_meaningful_rewrite(original, rewritten):
        return rewritten
    return ""
