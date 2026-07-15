"""Generate rewrite suggestions — ONLY via rewrite_pipeline.orchestrator."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

from rewrite_pipeline.bridge import build_rewrite_request, result_to_suggestion, stable_suggestion_id
from rewrite_pipeline.diagnostics import summarize_session_diagnostics
from rewrite_pipeline.env_verify import assert_llm_ready_or_raise, rewrite_settings
from rewrite_pipeline.models import FinalStatus
from rewrite_pipeline.orchestrator import run_rewrite

logger = logging.getLogger(__name__)

_SUGGESTION_CONCURRENCY = 3


async def generate_rewrite_suggestions(
    *,
    sections: list[dict[str, Any]],
    issues: list[dict[str, Any]],
    issue_to_sections: dict[str, list[str]],
    llm_config: dict[str, Any] | None,
    evidence_dir: str | Path | None = None,
    progress_callback: Any | None = None,
    document_id: str = "",
) -> list[dict[str, Any]]:
    """
    Sole rewrite generation entry used by rewrite_routes.

    Every category flows: Prompt → LLM → JSON → Rules → Semantic → Compliance → Quality → Reviewer.
    Validation failures never silently become deterministic rewrites.
    """
    _ = evidence_dir  # retained for API compatibility / image evidence resolution inside orchestrator
    settings = rewrite_settings()
    if settings.get("require_llm", True):
        assert_llm_ready_or_raise()
    if not llm_config or not llm_config.get("api_key"):
        raise RuntimeError(
            "LLM Configuration Failed: api_key missing. "
            "Suggested Fix: configure Azure/OpenAI in .env. Rewrite generation blocked."
        )

    section_by_id = {str(section["section_id"]): section for section in sections}
    work_items: list[tuple[dict[str, Any], dict[str, Any], str]] = []
    for issue in issues:
        issue_id = str(issue.get("id") or issue.get("issue_id") or "")
        linked_sections = issue_to_sections.get(issue_id) or []
        for section_id in linked_sections:
            section = section_by_id.get(section_id)
            if section:
                work_items.append((issue, section, section_id))

    total = len(work_items)
    if progress_callback:
        try:
            progress_callback(0, total)
        except Exception:
            logger.debug("Suggestion progress callback failed at start", exc_info=True)

    if not work_items:
        return []

    semaphore = asyncio.Semaphore(_SUGGESTION_CONCURRENCY)
    completed = 0
    lock = asyncio.Lock()

    async def _one(issue: dict[str, Any], section: dict[str, Any], section_id: str) -> dict[str, Any] | None:
        nonlocal completed
        issue_id = str(issue.get("id") or issue.get("issue_id") or "")
        async with semaphore:
            try:
                request = build_rewrite_request(
                    section=section,
                    issue=issue,
                    llm_config=llm_config,
                    document_id=document_id,
                )
                result = await run_rewrite(request)
                suggestion = result_to_suggestion(result, section=section, issue=issue)
                logger.info(
                    "rewrite_pipeline: suggestion=%s issue=%s section=%s status=%s llm_called=%s fallback=%s",
                    suggestion.get("suggestion_id"),
                    issue_id,
                    section_id,
                    result.status.value,
                    result.diagnostics.llm_called,
                    result.fallback,
                )
                # Always return diagnostic cards for failed_validation (no Accept).
                if result.status == FinalStatus.SKIPPED and not result.optimized_text:
                    return suggestion
                return suggestion
            except Exception as exc:
                logger.exception(
                    "rewrite_pipeline: hard failure issue=%s section=%s — no silent fallback",
                    issue_id,
                    section_id,
                )
                return {
                    "suggestion_id": stable_suggestion_id(
                        section_id=section_id,
                        issue_id=issue_id,
                        paragraph_id=str(issue.get("paragraph_id") or ""),
                        suffix="blocked",
                    ),
                    "action": "replace_text",
                    "original_text": str(issue.get("original_text") or ""),
                    "optimized_text": "",
                    "reason": f"Issue Detected: {exc}",
                    "status": "failed_validation",
                    "accept_disabled": True,
                    "fallback": False,
                    "llm_called": False,
                    "section_id": section_id,
                    "issue_id": issue_id,
                    "issue_type": str(issue.get("issue_type") or ""),
                    "diagnostics": {
                        "final_status": "failed_validation",
                        "issues": [
                            {
                                "component": "suggestion_generator",
                                "root_cause": str(exc),
                                "suggested_fix": "Inspect logs and LLM configuration",
                            }
                        ],
                    },
                    "validation_report": {"passed": False, "failures": [str(exc)]},
                    "pipeline": "rewrite_pipeline",
                }
            finally:
                async with lock:
                    completed += 1
                    if progress_callback:
                        try:
                            progress_callback(completed, total)
                        except Exception:
                            logger.debug("Suggestion progress callback failed", exc_info=True)

    results = await asyncio.gather(*[_one(issue, section, section_id) for issue, section, section_id in work_items])
    suggestions = [item for item in results if item]
    summary = summarize_session_diagnostics(suggestions)
    logger.info("rewrite_pipeline session summary: %s", summary)
    return suggestions
