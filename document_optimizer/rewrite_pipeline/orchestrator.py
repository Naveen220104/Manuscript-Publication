"""Orchestrator — ONLY entry point for rewrite generation."""
from __future__ import annotations

import logging
import re
from typing import Any

from rewrite_pipeline.env_verify import rewrite_settings
from rewrite_pipeline.json_parser import JsonParseError, parse_rewrite_json
from rewrite_pipeline.llm_client import LlmInfrastructureError, call_llm
from rewrite_pipeline.models import (
    FinalStatus,
    LlmJsonPayload,
    RewriteDiagnostics,
    RewriteRequest,
    RewriteResult,
    ValidationReport,
)
from rewrite_pipeline.prompt_builder import build_messages
from rewrite_pipeline.quality import analyze_quality
from rewrite_pipeline.retry_engine import run_with_retries
from rewrite_pipeline.reviewer import review_rewrite
from rewrite_pipeline.trace import RewriteTrace, prompt_hash, utc_now_iso
from rewrite_pipeline.validators import validate_compliance, validate_rules, validate_semantic

logger = logging.getLogger("rewrite_pipeline.orchestrator")


def _infra_fallback_text(original: str, issue_type: str) -> str:
    """Explicit infrastructure-only fallback. Never used for validation failures."""
    value = str(original or "").strip()
    if not value:
        return ""
    compact = re.sub(
        r"\b(in order to|due to the fact that|it is important to note that|please note that)\b",
        "",
        value,
        flags=re.IGNORECASE,
    )
    compact = re.sub(r"\s{2,}", " ", compact).strip(" ,")
    if compact and compact != value:
        return compact if compact.endswith((".", "?", "!")) else f"{compact}."
    # Minimal visible join for multi-line merge-like content
    lines = [line.strip() for line in value.splitlines() if line.strip()]
    if len(lines) > 1:
        body = "; ".join(line.rstrip(".") for line in lines[:-1])
        return f"{body}; and {lines[-1].rstrip('.')}."
    return value


async def run_rewrite(request: RewriteRequest) -> RewriteResult:
    """LLM-first rewrite with validation, reviewer, and explicit fallback policy."""
    settings = rewrite_settings()
    trace = RewriteTrace(request.request_id)
    trace.set(
        document_id=request.document_id,
        section_id=request.section_id,
        paragraph_id=request.paragraph_id,
        sentence_id=request.sentence_id,
        rewrite_category=request.category.value,
        selected_provider=str((request.llm_config or {}).get("display_model") or ""),
        selected_model=str((request.llm_config or {}).get("model") or ""),
        endpoint=str((request.llm_config or {}).get("api_base_url") or ""),
        deployment=str((request.llm_config or {}).get("model") or ""),
        temperature=request.temperature,
        max_tokens=request.max_tokens,
    )
    diagnostics = RewriteDiagnostics(
        request_id=request.request_id,
        document_id=request.document_id,
        section_id=request.section_id,
        paragraph_id=request.paragraph_id,
        sentence_id=request.sentence_id,
        rewrite_category=request.category.value,
        provider=str((request.llm_config or {}).get("display_model") or request.llm_config.get("model") or ""),
        model=str((request.llm_config or {}).get("model") or ""),
        endpoint=str((request.llm_config or {}).get("api_base_url") or ""),
        deployment=str((request.llm_config or {}).get("model") or ""),
        temperature=request.temperature,
        max_tokens=request.max_tokens,
        request_timestamp=utc_now_iso(),
    )
    validation = ValidationReport(passed=False)
    trace.event("orchestrator_start", "ok", issue_type=request.issue_type)

    # Image / non-text shortcuts still go through orchestrator with diagnostics.
    if request.category.value == "image_optimization":
        return await _handle_image(request, diagnostics, trace)

    if not request.original_text.strip():
        diagnostics.final_status = FinalStatus.SKIPPED.value
        diagnostics.issues.append(
            {
                "component": "orchestrator",
                "root_cause": "Empty original text",
                "suggested_fix": "Ensure checklist issue maps to paragraph text",
            }
        )
        trace.fail_stage(
            "input",
            component="orchestrator",
            root_cause="Empty original text",
            suggested_fix="Map checklist issue to non-empty paragraph",
        )
        return _empty_result(request, diagnostics, validation, FinalStatus.SKIPPED)

    max_retries = int(settings.get("max_retries", 3))
    semantic_min = float(settings.get("semantic_min", 0.82))
    completion_budget = int(settings.get("completion_token_budget", 4000) or 4000)
    retry_budget = int(settings.get("retry_token_budget", 8000) or 8000)
    # Ensure request carries the active runtime budget (not a stale dataclass default alone).
    if not request.max_tokens or int(request.max_tokens) < completion_budget:
        request.max_tokens = completion_budget
    diagnostics.max_tokens = request.max_tokens
    diagnostics.quality = {
        "llm_client_build_id": __import__(
            "rewrite_pipeline.llm_client", fromlist=["LLM_CLIENT_BUILD_ID"]
        ).LLM_CLIENT_BUILD_ID,
        "completion_token_budget": completion_budget,
        "retry_token_budget": retry_budget,
        "max_retries": max_retries,
        "retries_source": "REWRITE_MAX_RETRIES",
    }
    logger.info(
        "rewrite_orchestrator_config request_id=%s completion_token_budget=%s retry_token_budget=%s "
        "max_retries=%s (REWRITE_MAX_RETRIES) deployment=%s model=%s",
        request.request_id,
        completion_budget,
        retry_budget,
        max_retries,
        diagnostics.deployment,
        diagnostics.model,
    )

    async def _attempt(state) -> tuple[bool, LlmJsonPayload | None, list[str]]:
        nonlocal diagnostics, validation
        prior = list(state.failures or [])
        messages = build_messages(request, prior_failures=prior)
        prompt_text = "\n".join(m["content"] for m in messages)
        diagnostics.prompt_generated = True
        diagnostics.prompt_length = len(prompt_text)
        diagnostics.prompt_hash = prompt_hash(prompt_text)
        diagnostics.retry_count = max(0, state.attempt - 1)
        trace.set(prompt_length=diagnostics.prompt_length, prompt_hash=diagnostics.prompt_hash)
        trace.event("prompt_builder", "ok", attempt=state.attempt, prompt_length=diagnostics.prompt_length)

        try:
            llm_result = await call_llm(
                messages,
                request.llm_config,
                max_completion_tokens=request.max_tokens,
                retry_token_budget=retry_budget,
                orchestrator_attempt=state.attempt,
            )
        except LlmInfrastructureError:
            # Bubble infrastructure to outer handler — do not count as validation retry content.
            raise
        except Exception as exc:
            # Empty/malformed LLM content is retryable — never crash the request.
            diagnostics.llm_called = True
            diagnostics.failed_stage = "llm_client"
            diagnostics.issues.append(
                {
                    "component": "llm_client",
                    "root_cause": str(exc),
                    "suggested_fix": "Retry rewrite; empty or invalid LLM content is not accepted",
                }
            )
            trace.event("llm_call", "fail", attempt=state.attempt, error=str(exc))
            return False, None, [f"LLM call failed: {exc}"]

        diagnostics.llm_called = True
        diagnostics.authentication = "success"
        diagnostics.endpoint = llm_result.endpoint or diagnostics.endpoint
        diagnostics.model = llm_result.model or diagnostics.model
        diagnostics.latency_ms = llm_result.latency_ms
        diagnostics.response_timestamp = utc_now_iso()
        trace.event(
            "llm_call",
            "ok",
            attempt=state.attempt,
            latency_ms=llm_result.latency_ms,
            endpoint=llm_result.endpoint,
        )

        try:
            parsed = parse_rewrite_json(llm_result.text)
            diagnostics.json_parsing = "ok"
            validation.json_ok = True
            trace.event("json_parser", "ok", attempt=state.attempt)
        except JsonParseError as exc:
            diagnostics.json_parsing = "fail"
            diagnostics.failed_stage = "json_parser"
            validation.json_ok = False
            trace.event("json_parser", "fail", attempt=state.attempt, error=str(exc))
            return False, None, [f"JSON validation failed: {exc}"]

        payload = LlmJsonPayload.from_dict(parsed, original=request.original_text)
        if not payload.after.strip() and request.category.value != "delete_content":
            diagnostics.failed_stage = "llm_empty_after"
            return False, payload, ["LLM after text is empty"]

        rule = validate_rules(request.original_text, payload.after, category=request.category.value)
        validation.rule_ok = bool(rule.get("ok"))
        diagnostics.rule_validation = "pass" if rule.get("ok") else "fail"
        trace.event("rule_validator", "ok" if rule.get("ok") else "fail", failures=rule.get("failures"))

        sem = validate_semantic(
            request.original_text,
            payload.after,
            min_score=semantic_min,
            category=request.category.value,
        )
        validation.semantic_ok = bool(sem.get("ok"))
        validation.semantic_score = float(sem.get("score") or 0)
        diagnostics.semantic_score = validation.semantic_score
        trace.event("semantic_validator", "ok" if sem.get("ok") else "fail", score=validation.semantic_score)

        comp = validate_compliance(
            request.original_text,
            payload.after,
            category=request.category.value,
        )
        validation.compliance_ok = bool(comp.get("ok"))
        validation.compliance_score = float(comp.get("score") or 0)
        diagnostics.compliance_score = validation.compliance_score
        trace.event("compliance_validator", "ok" if comp.get("ok") else "fail", score=validation.compliance_score)

        meaning = float(sem.get("score") or 0)
        validation.meaning_score = meaning
        diagnostics.meaning_score = meaning
        quality = analyze_quality(
            request.original_text,
            payload.after,
            meaning_score=meaning,
            compliance_score=validation.compliance_score,
        )
        # Preserve runtime fingerprint when quality analyzer replaces the dict.
        quality = {
            **dict(diagnostics.quality or {}),
            **dict(quality or {}),
        }
        diagnostics.quality = quality
        validation.overall_rewrite_score = float(quality.get("overall_rewrite_score") or 0)
        trace.event("quality_analyzer", "ok", overall=validation.overall_rewrite_score)

        failures = list(rule.get("failures") or []) + list(sem.get("failures") or []) + list(comp.get("failures") or [])
        if failures:
            validation.failures = failures
            validation.passed = False
            if rule.get("failures"):
                diagnostics.failed_stage = "rule_validator"
            elif sem.get("failures"):
                diagnostics.failed_stage = "semantic_validator"
            else:
                diagnostics.failed_stage = "compliance_validator"
            return False, payload, failures

        try:
            review = await review_rewrite(
                original=request.original_text,
                rewritten=payload.after,
                category=request.category.value,
                rule=request.checklist_rule or payload.rule_triggered,
                llm_config=request.llm_config,
            )
        except LlmInfrastructureError:
            raise
        except Exception as exc:
            diagnostics.failed_stage = "ai_reviewer"
            return False, payload, [f"AI reviewer failed: {exc}"]

        validation.reviewer_ok = bool(review.get("ok"))
        validation.reviewer_score = float(review.get("score") or 0)
        diagnostics.reviewer_score = validation.reviewer_score
        trace.event(
            "ai_reviewer",
            "ok" if review.get("ok") else "fail",
            score=validation.reviewer_score,
            issues=review.get("issues"),
        )
        if not review.get("ok"):
            review_failures = list(review.get("issues") or []) or ["AI reviewer rejected rewrite"]
            validation.failures = review_failures
            validation.passed = False
            diagnostics.failed_stage = "ai_reviewer"
            return False, payload, review_failures

        validation.passed = True
        validation.failures = []
        diagnostics.failed_stage = ""
        return True, payload, []

    try:
        ok, payload, state = await run_with_retries(max_retries=max_retries, attempt_fn=_attempt)
    except LlmInfrastructureError as exc:
        return _infrastructure_fallback(request, diagnostics, validation, trace, exc)

    diagnostics.retry_count = max(0, state.attempt - 1)
    diagnostics.response_timestamp = diagnostics.response_timestamp or utc_now_iso()

    if ok and payload is not None:
        diagnostics.final_status = FinalStatus.ACCEPTED.value
        trace.event("orchestrator_complete", "ok", final_status=FinalStatus.ACCEPTED.value)
        return RewriteResult(
            status=FinalStatus.ACCEPTED,
            original_text=request.original_text,
            optimized_text=payload.after,
            reason=payload.reason or request.checklist_rule or "LLM rewrite accepted",
            confidence=payload.confidence or 0.9,
            action=request.action,
            apply_mode=request.apply_mode,
            target_paragraph_id=request.paragraph_id,
            section_id=request.section_id,
            section_title=str(request.section.get("heading") or ""),
            issue_id=request.issue_id,
            issue_type=request.issue_type,
            merge_paragraph_ids=list(request.merge_paragraph_ids),
            diagnostics=diagnostics,
            validation=validation,
            fallback=False,
            used_llm=True,
            rule_triggered=payload.rule_triggered or request.checklist_rule,
            changes=payload.changes,
        )

    # Validation exhausted — NEVER deterministic rewrite.
    diagnostics.final_status = FinalStatus.FAILED_VALIDATION.value
    if not diagnostics.failed_stage:
        diagnostics.failed_stage = "validation_pipeline"
    diagnostics.issues.append(
        {
            "component": "validation_pipeline",
            "root_cause": "; ".join(state.failures) or "Retry exhaustion",
            "suggested_fix": "Inspect diagnostics, adjust prompt/category, or fix source mapping",
        }
    )
    validation.passed = False
    if state.failures:
        validation.failures = list(state.failures)
    trace.fail_stage(
        "retry_engine",
        component="validation_pipeline",
        root_cause="; ".join(state.failures) or "Retry exhaustion",
        suggested_fix="Do not accept invalid rewrite; regenerate after fixing root cause",
    )
    return RewriteResult(
        status=FinalStatus.FAILED_VALIDATION,
        original_text=request.original_text,
        optimized_text=payload.after if payload else "",
        reason="; ".join(validation.failures) or "Rewrite failed validation after retries",
        confidence=0.0,
        action=request.action,
        apply_mode=request.apply_mode,
        target_paragraph_id=request.paragraph_id,
        section_id=request.section_id,
        section_title=str(request.section.get("heading") or ""),
        issue_id=request.issue_id,
        issue_type=request.issue_type,
        merge_paragraph_ids=list(request.merge_paragraph_ids),
        diagnostics=diagnostics,
        validation=validation,
        fallback=False,
        used_llm=diagnostics.llm_called,
        rule_triggered=request.checklist_rule,
        changes=[],
    )


def _infrastructure_fallback(
    request: RewriteRequest,
    diagnostics: RewriteDiagnostics,
    validation: ValidationReport,
    trace: RewriteTrace,
    exc: LlmInfrastructureError,
) -> RewriteResult:
    diagnostics.llm_called = True
    diagnostics.fallback_triggered = True
    diagnostics.fallback_reason = exc.reason_code
    diagnostics.fallback_exception = str(exc)
    diagnostics.fallback_strategy = "deterministic_infrastructure_fallback"
    diagnostics.authentication = "failed" if exc.reason_code == "authentication_failure" else diagnostics.authentication
    diagnostics.final_status = FinalStatus.FALLBACK.value
    diagnostics.issues.append(
        {
            "component": "llm_client",
            "root_cause": str(exc),
            "suggested_fix": "Restore API connectivity/credentials; fallback used only due to infrastructure failure",
        }
    )
    trace.event(
        "fallback_triggered",
        "ok",
        reason=exc.reason_code,
        exception=str(exc),
        strategy="deterministic_infrastructure_fallback",
    )
    logger.error(
        "Fallback Triggered request_id=%s reason=%s exception=%s",
        request.request_id,
        exc.reason_code,
        exc,
    )
    text = _infra_fallback_text(request.original_text, request.issue_type)
    validation.passed = bool(text)
    validation.failures = [f"Infrastructure fallback: {exc.reason_code}"]
    return RewriteResult(
        status=FinalStatus.FALLBACK,
        original_text=request.original_text,
        optimized_text=text,
        reason=f"Fallback Triggered ({exc.reason_code}): {exc}",
        confidence=0.4,
        action=request.action,
        apply_mode=request.apply_mode,
        target_paragraph_id=request.paragraph_id,
        section_id=request.section_id,
        section_title=str(request.section.get("heading") or ""),
        issue_id=request.issue_id,
        issue_type=request.issue_type,
        merge_paragraph_ids=list(request.merge_paragraph_ids),
        diagnostics=diagnostics,
        validation=validation,
        fallback=True,
        used_llm=False,
        rule_triggered=request.checklist_rule,
        changes=[],
    )


async def _handle_image(
    request: RewriteRequest,
    diagnostics: RewriteDiagnostics,
    trace: RewriteTrace,
) -> RewriteResult:
    """Image optimization still enters via orchestrator; may use existing image helper."""
    diagnostics.llm_called = False
    diagnostics.final_status = FinalStatus.ACCEPTED.value
    validation = ValidationReport(passed=True, rule_ok=True, semantic_ok=True, compliance_ok=True, reviewer_ok=True)
    trace.event("image_optimization", "ok", note="Delegated to image optimizer path with audit")
    try:
        from rewrite_engine.image_optimizer import build_image_optimization_suggestion

        suggestion = build_image_optimization_suggestion(
            section=request.section,
            issue=request.issue,
            evidence_dir=None,
        )
        if suggestion:
            return RewriteResult(
                status=FinalStatus.ACCEPTED,
                original_text=str(suggestion.get("original_text") or "[Image]"),
                optimized_text=str(suggestion.get("optimized_text") or suggestion.get("original_text") or "[Image]"),
                reason=str(suggestion.get("reason") or "Image optimization"),
                confidence=float(suggestion.get("confidence") or 0.8),
                action=str(suggestion.get("action") or "crop_image"),
                apply_mode=str(suggestion.get("apply_mode") or "image"),
                target_paragraph_id=str(suggestion.get("target_paragraph_id") or request.paragraph_id),
                section_id=request.section_id,
                section_title=str(request.section.get("heading") or ""),
                issue_id=request.issue_id,
                issue_type=request.issue_type,
                merge_paragraph_ids=list(suggestion.get("merge_paragraph_ids") or []),
                diagnostics=diagnostics,
                validation=validation,
                fallback=False,
                used_llm=False,
                rule_triggered=request.checklist_rule,
                changes=[],
            )
    except Exception as exc:
        diagnostics.final_status = FinalStatus.FAILED_VALIDATION.value
        diagnostics.issues.append(
            {"component": "image_optimizer", "root_cause": str(exc), "suggested_fix": "Check image assets/evidence paths"}
        )
        validation.passed = False
        validation.failures = [str(exc)]
    return _empty_result(request, diagnostics, validation, FinalStatus.FAILED_VALIDATION)


def _empty_result(
    request: RewriteRequest,
    diagnostics: RewriteDiagnostics,
    validation: ValidationReport,
    status: FinalStatus,
) -> RewriteResult:
    return RewriteResult(
        status=status,
        original_text=request.original_text,
        optimized_text="",
        reason=diagnostics.issues[0]["root_cause"] if diagnostics.issues else status.value,
        confidence=0.0,
        action=request.action,
        apply_mode=request.apply_mode,
        target_paragraph_id=request.paragraph_id,
        section_id=request.section_id,
        section_title=str(request.section.get("heading") or ""),
        issue_id=request.issue_id,
        issue_type=request.issue_type,
        merge_paragraph_ids=list(request.merge_paragraph_ids),
        diagnostics=diagnostics,
        validation=validation,
        fallback=False,
        used_llm=False,
    )
