"""AI self-reviewer — second LLM pass gates UI delivery."""
from __future__ import annotations

import logging
from typing import Any

from rewrite_pipeline.env_verify import rewrite_settings
from rewrite_pipeline.json_parser import JsonParseError, parse_reviewer_json
from rewrite_pipeline.llm_client import LlmInfrastructureError, call_llm
from rewrite_pipeline.prompt_builder import build_reviewer_messages

logger = logging.getLogger("rewrite_pipeline.reviewer")


async def review_rewrite(
    *,
    original: str,
    rewritten: str,
    category: str,
    rule: str,
    llm_config: dict[str, Any],
) -> dict[str, Any]:
    settings = rewrite_settings()
    min_score = float(settings.get("reviewer_min", 70.0))
    if not settings.get("self_review_enabled", True):
        return {
            "ok": True,
            "score": 100.0,
            "accept": True,
            "issues": [],
            "summary": "Self-review disabled by configuration",
            "skipped": True,
        }

    messages = build_reviewer_messages(
        original=original,
        rewritten=rewritten,
        category=category,
        rule=rule,
    )
    try:
        reviewer_budget = max(2000, int(settings.get("completion_token_budget", 4000) or 4000) // 2)
        retry_budget = int(settings.get("retry_token_budget", 8000) or 8000)
        result = await call_llm(
            messages,
            llm_config,
            max_completion_tokens=reviewer_budget,
            retry_token_budget=retry_budget,
            orchestrator_attempt=1,
        )
        parsed = parse_reviewer_json(result.text)
    except LlmInfrastructureError:
        raise
    except (JsonParseError, RuntimeError) as exc:
        logger.warning("Reviewer parse/content failure: %s", exc)
        # Heuristic fallback reviewer (still not deterministic rewrite of content)
        from rewrite_pipeline.validators.semantic_validator import validate_semantic
        from rewrite_pipeline.validators.compliance_validator import validate_compliance

        sem = validate_semantic(original, rewritten, min_score=0.75)
        comp = validate_compliance(original, rewritten)
        score = round(((sem.get("score") or 0) * 50) + ((comp.get("score") or 0) * 50), 2)
        accept = bool(sem.get("ok") and comp.get("ok") and score >= min_score)
        return {
            "ok": accept,
            "score": score,
            "accept": accept,
            "issues": list(sem.get("failures") or []) + list(comp.get("failures") or []) + [str(exc)],
            "summary": "Heuristic reviewer used after LLM reviewer parse failure",
            "skipped": False,
            "latency_ms": 0,
        }

    score = float(parsed.get("score") or 0)
    accept = bool(parsed.get("accept")) and score >= min_score
    issues = list(parsed.get("issues") or [])
    if score < min_score:
        issues.append(f"Reviewer score {score} below minimum {min_score}")
        accept = False
    return {
        "ok": accept,
        "score": score,
        "accept": accept,
        "issues": issues,
        "summary": parsed.get("summary") or "",
        "skipped": False,
        "latency_ms": result.latency_ms,
    }
