"""Developer diagnostics helpers."""
from __future__ import annotations

from typing import Any

from rewrite_pipeline.models import RewriteDiagnostics
from rewrite_pipeline.suggestion_filter import suggestion_status, summarize_rewrite_filter


def summarize_session_diagnostics(
    suggestions: list[dict[str, Any]],
    *,
    failed_suggestions: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Summarize validated suggestions; merge optional failed_suggestions for Rewrite Summary."""
    rows = []
    llm_called = 0
    fallback = 0
    accepted_ready = 0
    for item in suggestions or []:
        diag = item.get("diagnostics") if isinstance(item.get("diagnostics"), dict) else {}
        status = suggestion_status(item)
        if diag.get("llm_called") or item.get("llm_called"):
            llm_called += 1
        if item.get("fallback") or diag.get("fallback_triggered"):
            fallback += 1
        if status == "pending" and not item.get("accept_disabled"):
            accepted_ready += 1
        rows.append(
            {
                "suggestion_id": item.get("suggestion_id"),
                "issue_id": item.get("issue_id"),
                "section_id": item.get("section_id"),
                "llm_called": bool(diag.get("llm_called") or item.get("llm_called")),
                "provider": diag.get("provider") or diag.get("model"),
                "latency_ms": diag.get("latency_ms"),
                "retry_count": diag.get("retry_count"),
                "semantic_score": diag.get("semantic_score"),
                "compliance_score": diag.get("compliance_score"),
                "reviewer_score": diag.get("reviewer_score"),
                "final_status": diag.get("final_status") or status,
                "fallback": bool(item.get("fallback")),
                "validation_result": (item.get("validation_report") or {}).get("passed"),
            }
        )
    failed = list(failed_suggestions or [])
    filter_summary = summarize_rewrite_filter(validated=list(suggestions or []), failed=failed)
    return {
        "total": len(suggestions or []),
        "validated_count": len(suggestions or []),
        "llm_called_count": llm_called,
        "fallback_count": fallback,
        "failed_validation_count": len(failed),
        "rejected_suggestions_count": len(failed),
        "pending_count": accepted_ready,
        "accepted_count": filter_summary["accepted_count"],
        "rejected_count": filter_summary["rejected_count"],
        "failure_reasons": filter_summary["failure_reasons"],
        "suggestions": rows,
        "failed_suggestions": failed,
        "rewrite_summary": {
            "validated_suggestions": len(suggestions or []),
            "rejected_suggestions": len(failed),
            "reasons": [row["reason"] for row in filter_summary["failure_reasons"]],
        },
    }


def format_issue_card(diagnostics: RewriteDiagnostics | dict[str, Any]) -> dict[str, str]:
    data = diagnostics.to_dict() if isinstance(diagnostics, RewriteDiagnostics) else dict(diagnostics or {})
    issues = data.get("issues") or []
    first = issues[0] if issues else {}
    return {
        "issue_detected": "YES" if issues or data.get("final_status") in {"failed_validation", "blocked"} else "NO",
        "component": str(first.get("component") or data.get("rewrite_category") or "rewrite_pipeline"),
        "root_cause": str(first.get("root_cause") or data.get("fallback_reason") or data.get("final_status") or ""),
        "suggested_fix": str(first.get("suggested_fix") or ""),
        "recommended_action": "Inspect Developer Diagnostics; do not accept invalid rewrites.",
    }
