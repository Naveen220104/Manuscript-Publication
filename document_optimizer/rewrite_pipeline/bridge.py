"""Bridge RewriteResult → Interactive Review suggestion schema."""
from __future__ import annotations

import re
from typing import Any

from rewrite_engine.content_blocks import strategy_for_issue_type
from rewrite_engine.review_presentation import catalog_for_issue_type, enrich_suggestion_review_metadata
from rewrite_pipeline.models import (
    ISSUE_TYPE_TO_CATEGORY,
    FinalStatus,
    RewriteCategory,
    RewriteRequest,
    RewriteResult,
)
from rewrite_pipeline.trace import new_request_id


def _safe_id_part(value: Any, *, fallback: str = "x") -> str:
    text = re.sub(r"[^A-Za-z0-9._-]+", "-", str(value or "").strip())
    text = text.strip("-")[:80]
    return text or fallback


def stable_suggestion_id(
    *,
    section_id: str,
    issue_id: str,
    paragraph_id: str = "",
    suffix: str = "",
) -> str:
    """Deterministic suggestion_id so regenerate/Accept share one identity."""
    parts = [
        "sug",
        _safe_id_part(section_id, fallback="section"),
        _safe_id_part(issue_id, fallback="issue"),
    ]
    if paragraph_id:
        parts.append(_safe_id_part(paragraph_id, fallback="p"))
    if suffix:
        parts.append(_safe_id_part(suffix, fallback="extra"))
    return "-".join(parts)


def _display_action(issue_type: str, action: str) -> str:
    if action == "replace_text":
        if issue_type in {"verbosity_wordiness", "over_explanation", "low_information_density"}:
            return "edit_sentence"
        if issue_type == "passive_voice_overuse":
            return "improve_gxp_language"
    return action


def resolve_target_scope(section: dict[str, Any], issue: dict[str, Any]) -> tuple[str, list[str], str]:
    """Return (paragraph_id, merge_ids, original_text)."""
    issue_text = str(issue.get("original_text") or "").strip()
    paragraphs = list(section.get("paragraphs") or [])
    strategy = strategy_for_issue_type(str(issue.get("issue_type") or ""))
    action = strategy.get("action") or "replace_text"

    # Prefer content-block resolution for merges so Accept gets real multi-paragraph anchors.
    if action == "merge_paragraphs":
        try:
            from rewrite_engine.content_blocks import MAX_MERGE_PARAGRAPHS, resolve_content_block

            block = resolve_content_block(section, issue)
            # Oversized blocks (common on single-section PDF→DOCX maps) are unsafe — use text match.
            if block and 2 <= len(block.paragraph_ids) <= MAX_MERGE_PARAGRAPHS:
                merge_ids = [str(pid) for pid in block.paragraph_ids if str(pid).strip()]
                original = "\n".join(
                    str(p.get("text") or "").strip()
                    for p in (block.paragraphs or [])
                    if str(p.get("text") or "").strip()
                )
                return merge_ids[0], merge_ids, original or issue_text
        except Exception:
            pass

    matched: list[dict[str, Any]] = []
    if issue_text:
        lines = [line.strip() for line in issue_text.splitlines() if line.strip()]
        if len(lines) < 2:
            lines = [part.strip() for part in re.split(r"(?<=[.:;])\s+", issue_text) if part.strip()] or [issue_text]
        keys = {_strip_list_marker(line) or re_norm(line) for line in lines}
        for paragraph in paragraphs:
            if paragraph.get("is_heading"):
                continue
            text = str(paragraph.get("text") or "").strip()
            if not text:
                continue
            key = _strip_list_marker(text) or re_norm(text)
            if key in keys or _paragraph_matches_issue_line(text, issue_text):
                matched.append(paragraph)
            if len(matched) >= 12:
                break

    if action == "merge_paragraphs" and len(matched) >= 2:
        merge_ids = [str(p.get("paragraph_id") or "") for p in matched if p.get("paragraph_id")]
        original = "\n".join(str(p.get("text") or "").strip() for p in matched)
        return merge_ids[0], merge_ids, original

    if matched:
        paragraph = matched[0]
        pid = str(paragraph.get("paragraph_id") or "")
        text = issue_text or str(paragraph.get("text") or "").strip()
        # Single-paragraph "merge" of inlined bullets: still anchor that one paragraph.
        return pid, [pid] if pid else [], text

    # Fallback first body paragraph
    for paragraph in paragraphs:
        if paragraph.get("is_heading"):
            continue
        text = str(paragraph.get("text") or "").strip()
        if text:
            pid = str(paragraph.get("paragraph_id") or "")
            return pid, [pid] if pid else [], issue_text or text
    return "", [], issue_text


def re_norm(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip().lower()


def _strip_list_marker(text: str) -> str:
    normalized = re_norm(text)
    return re.sub(r"^(?:[a-z]\.|[0-9]+(?:\.[0-9]+)*\.|[ivxlcdm]+\.)\s+", "", normalized, flags=re.IGNORECASE)


def _paragraph_matches_issue_line(paragraph_text: str, issue_line: str) -> bool:
    para_key = _strip_list_marker(paragraph_text) or re_norm(paragraph_text)
    line_key = _strip_list_marker(issue_line) or re_norm(issue_line)
    if not para_key or not line_key:
        return False
    return para_key == line_key or (len(line_key) > 12 and (line_key[:80] in para_key or para_key[:80] in line_key))


def build_rewrite_request(
    *,
    section: dict[str, Any],
    issue: dict[str, Any],
    llm_config: dict[str, Any],
    document_id: str = "",
) -> RewriteRequest:
    issue_type = str(issue.get("issue_type") or "")
    strategy = strategy_for_issue_type(issue_type)
    action = _display_action(issue_type, strategy.get("action") or "replace_text")
    apply_mode = str(strategy.get("apply_mode") or "replace_paragraph")
    category = ISSUE_TYPE_TO_CATEGORY.get(issue_type, RewriteCategory.GENERIC)
    catalog = catalog_for_issue_type(issue_type)
    paragraph_id, merge_ids, original = resolve_target_scope(section, issue)
    try:
        from rewrite_pipeline.env_verify import rewrite_settings

        budget = int(rewrite_settings().get("completion_token_budget", 4000) or 4000)
    except Exception:
        budget = 4000
    return RewriteRequest(
        request_id=new_request_id(),
        document_id=document_id or str(section.get("document_id") or ""),
        section_id=str(section.get("section_id") or ""),
        paragraph_id=paragraph_id,
        sentence_id="",
        issue_id=str(issue.get("id") or issue.get("issue_id") or ""),
        issue_type=issue_type,
        category=category,
        original_text=original,
        section=section,
        issue=issue,
        llm_config=llm_config or {},
        merge_paragraph_ids=merge_ids,
        action=action,
        apply_mode=apply_mode if action != "merge_paragraphs" else "merge",
        checklist_rule=str(issue.get("recommended_action") or catalog.get("rule") or ""),
        max_tokens=budget,
    )


def result_to_suggestion(
    result: RewriteResult,
    *,
    section: dict[str, Any],
    issue: dict[str, Any],
) -> dict[str, Any]:
    suggestion_id = stable_suggestion_id(
        section_id=result.section_id,
        issue_id=result.issue_id or str(issue.get("id") or issue.get("issue_id") or ""),
        paragraph_id=result.target_paragraph_id,
    )
    catalog = catalog_for_issue_type(result.issue_type)
    status = "pending"
    if result.status == FinalStatus.FAILED_VALIDATION:
        status = "failed_validation"
    elif result.status == FinalStatus.BLOCKED:
        status = "blocked"
    elif result.status == FinalStatus.SKIPPED:
        status = "skipped"
    elif result.status == FinalStatus.FALLBACK:
        status = "pending"

    payload: dict[str, Any] = {
        "suggestion_id": suggestion_id,
        "action": result.action,
        "apply_mode": result.apply_mode,
        "original_text": result.original_text,
        "optimized_text": result.optimized_text,
        "rewritten_text": result.optimized_text,
        "old_text": result.original_text,
        "new_text": result.optimized_text,
        "before_text": result.original_text,
        "after_text": result.optimized_text,
        "reason": result.reason,
        "rewrite_reason": result.reason,
        "confidence": result.confidence,
        "target_paragraph_id": result.target_paragraph_id,
        "section_id": result.section_id,
        "section_title": result.section_title or str(section.get("heading") or ""),
        "issue_id": result.issue_id,
        "issue_type": result.issue_type,
        "merge_paragraph_ids": result.merge_paragraph_ids,
        "section_paragraph_ids": [
            str(p.get("paragraph_id") or "")
            for p in (section.get("paragraphs") or [])
            if str(p.get("paragraph_id") or "").strip() and not p.get("is_heading")
        ][:200],
        "status": status,
        "fallback": bool(result.fallback),
        "used_llm": bool(result.used_llm),
        "llm_called": bool(result.diagnostics.llm_called),
        "checklist_rule": result.rule_triggered or catalog.get("rule"),
        "optimization_type": catalog.get("optimization_type"),
        "pipeline": "rewrite_pipeline",
        "diagnostics": result.diagnostics.to_dict(),
        "validation_report": result.validation.to_dict(),
        "changes": result.changes,
    }
    if result.status == FinalStatus.FAILED_VALIDATION:
        payload["accept_disabled"] = True
        payload["review_ready"] = True
    enriched = enrich_suggestion_review_metadata(payload, section=section, issue=issue)
    enriched["diagnostics"] = payload["diagnostics"]
    enriched["validation_report"] = payload["validation_report"]
    enriched["accept_disabled"] = bool(payload.get("accept_disabled"))
    enriched["fallback"] = bool(result.fallback)
    enriched["llm_called"] = bool(result.diagnostics.llm_called)
    enriched["status"] = status

    # Never leave AFTER blank without an explanation for the Interactive Review UI.
    after_text = str(enriched.get("optimized_text") or enriched.get("after_text") or "").strip()
    if not after_text and status in {"failed_validation", "blocked", "skipped"}:
        diag = payload.get("diagnostics") or {}
        validation = payload.get("validation_report") or {}
        failures = list(validation.get("failures") or [])
        root = ""
        for issue_row in diag.get("issues") or []:
            if isinstance(issue_row, dict) and issue_row.get("root_cause"):
                root = str(issue_row.get("root_cause"))
                break
        reason = str(enriched.get("reason") or root or "Rewrite failed validation")
        failed_stage = str(diag.get("failed_stage") or "validation_pipeline")
        display = (
            f"[Rewrite unavailable]\n"
            f"Failed stage: {failed_stage}\n"
            f"Reason: {reason}\n"
            f"Semantic score: {diag.get('semantic_score', validation.get('semantic_score', '—'))}\n"
            f"Reviewer score: {diag.get('reviewer_score', validation.get('reviewer_score', '—'))}\n"
            f"Retries: {diag.get('retry_count', 0)}"
        )
        if failures:
            display += "\nFailures:\n- " + "\n- ".join(str(item) for item in failures[:6])
        enriched["display_after"] = display
        enriched["after_text"] = display
        enriched["optimized_text"] = ""  # keep apply payload empty; UI uses display_after
        enriched["new_text"] = ""
        enriched["rewritten_text"] = ""
        enriched["empty_after_diagnostics"] = True
    return enriched
