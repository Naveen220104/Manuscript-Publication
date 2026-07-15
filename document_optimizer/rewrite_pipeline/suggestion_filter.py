"""Partition validated vs failed rewrite suggestions for user vs developer surfaces."""
from __future__ import annotations

from typing import Any

ACTIONABLE_STATUSES = frozenset({"pending", "accepted", "rejected"})
FAILED_STATUSES = frozenset(
    {
        "failed_validation",
        "blocked",
        "skipped",
        "llm_failed",
        "parse_failed",
        "compliance_failed",
        "semantic_failed",
        "reviewer_failed",
        "infrastructure_failed",
    }
)


def suggestion_status(item: dict[str, Any] | None) -> str:
    return str((item or {}).get("status") or "").strip().lower()


def is_actionable_suggestion(item: dict[str, Any] | None) -> bool:
    """User-facing rewrite cards: pending/accepted/rejected only."""
    if not item:
        return False
    status = suggestion_status(item)
    if status in FAILED_STATUSES:
        return False
    if item.get("accept_disabled") and status not in {"accepted", "rejected"}:
        return False
    if status in ACTIONABLE_STATUSES:
        return True
    # Legacy empty status treated as pending when not explicitly failed.
    return not status and not item.get("accept_disabled")


def is_failed_suggestion(item: dict[str, Any] | None) -> bool:
    if not item:
        return False
    status = suggestion_status(item)
    if status in FAILED_STATUSES:
        return True
    if item.get("accept_disabled") and status not in {"accepted", "rejected"}:
        return True
    diag = item.get("diagnostics") if isinstance(item.get("diagnostics"), dict) else {}
    final_status = str(diag.get("final_status") or "").strip().lower()
    return final_status in FAILED_STATUSES


def to_failed_diagnostic_record(item: dict[str, Any]) -> dict[str, Any]:
    """Compact developer-only record for session.failed_suggestions."""
    diag = item.get("diagnostics") if isinstance(item.get("diagnostics"), dict) else {}
    validation = item.get("validation_report") if isinstance(item.get("validation_report"), dict) else {}
    failures = list(validation.get("failures") or [])
    root = ""
    for issue_row in diag.get("issues") or []:
        if isinstance(issue_row, dict) and issue_row.get("root_cause"):
            root = str(issue_row.get("root_cause"))
            break
    return {
        "suggestion_id": item.get("suggestion_id"),
        "issue_id": item.get("issue_id"),
        "issue_type": item.get("issue_type"),
        "category": item.get("optimization_type") or item.get("action") or item.get("issue_type"),
        "section_id": item.get("section_id"),
        "section_title": item.get("section_title"),
        "status": suggestion_status(item) or "failed_validation",
        "failed_stage": diag.get("failed_stage") or "validation_pipeline",
        "semantic_score": diag.get("semantic_score", validation.get("semantic_score")),
        "compliance_score": diag.get("compliance_score", validation.get("compliance_score")),
        "compliance_result": bool(validation.get("compliance_ok"))
        if "compliance_ok" in validation
        else validation.get("compliance_score"),
        "reviewer_score": diag.get("reviewer_score", validation.get("reviewer_score")),
        "retry_count": diag.get("retry_count", 0),
        "failure_reason": str(item.get("reason") or root or (failures[0] if failures else "Rewrite failed validation")),
        "failures": failures[:12],
        "llm_provider": diag.get("provider") or diag.get("model"),
        "model": diag.get("model") or diag.get("deployment"),
        "latency_ms": diag.get("latency_ms"),
        "llm_called": bool(diag.get("llm_called") or item.get("llm_called")),
        "pipeline": item.get("pipeline") or "rewrite_pipeline",
    }


def partition_suggestions(
    suggestions: list[dict[str, Any]] | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split generation output into (validated_suggestions, failed_suggestions)."""
    validated: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    for item in suggestions or []:
        if not isinstance(item, dict):
            continue
        if is_failed_suggestion(item) and not is_actionable_suggestion(item):
            failed.append(to_failed_diagnostic_record(item))
        elif is_actionable_suggestion(item):
            validated.append(item)
        else:
            failed.append(to_failed_diagnostic_record(item))
    return validated, failed


def summarize_rewrite_filter(
    *,
    validated: list[dict[str, Any]],
    failed: list[dict[str, Any]],
) -> dict[str, Any]:
    reason_counts: dict[str, int] = {}
    for item in failed:
        reason = str(item.get("failure_reason") or item.get("failed_stage") or "unknown")
        # Collapse long reasons to first clause for summary buckets.
        key = reason.split(";")[0].strip()[:120] or "unknown"
        reason_counts[key] = reason_counts.get(key, 0) + 1
    return {
        "validated_count": len(validated),
        "failed_count": len(failed),
        "pending_count": sum(1 for i in validated if suggestion_status(i) in {"", "pending"}),
        "accepted_count": sum(1 for i in validated if suggestion_status(i) == "accepted"),
        "rejected_count": sum(1 for i in validated if suggestion_status(i) == "rejected"),
        "failure_reasons": [
            {"reason": reason, "count": count}
            for reason, count in sorted(reason_counts.items(), key=lambda kv: (-kv[1], kv[0]))
        ],
        "failed_suggestions": failed,
    }
