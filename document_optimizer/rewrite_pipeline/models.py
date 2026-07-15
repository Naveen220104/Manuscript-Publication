"""Rewrite pipeline data models — request, LLM JSON, validation, diagnostics."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any


class RewriteCategory(str, Enum):
    EDIT_SENTENCE = "edit_sentence"
    MERGE_CONTENT = "merge_content"
    SIMPLIFY_LANGUAGE = "simplify_language"
    REDUCE_REDUNDANCY = "reduce_redundancy"
    CHECKLIST = "checklist"
    FLOWCHART = "flowchart"
    IMAGE_OPTIMIZATION = "image_optimization"
    DELETE_CONTENT = "delete_content"
    SPLIT_CONTENT = "split_content"
    IMPROVE_GXP = "improve_gxp_language"
    GENERIC = "generic"


class FinalStatus(str, Enum):
    ACCEPTED = "accepted"  # ready for UI as pending suggestion
    FAILED_VALIDATION = "failed_validation"
    FALLBACK = "fallback"  # infrastructure-only deterministic
    BLOCKED = "blocked"  # LLM unhealthy / require_llm
    SKIPPED = "skipped"


ISSUE_TYPE_TO_CATEGORY: dict[str, RewriteCategory] = {
    "verbosity_wordiness": RewriteCategory.SIMPLIFY_LANGUAGE,
    "over_explanation": RewriteCategory.SIMPLIFY_LANGUAGE,
    "low_information_density": RewriteCategory.REDUCE_REDUNDANCY,
    "passive_voice_overuse": RewriteCategory.IMPROVE_GXP,
    "merge_content": RewriteCategory.MERGE_CONTENT,
    "semantic_redundancy": RewriteCategory.MERGE_CONTENT,
    "repeated_definitions": RewriteCategory.MERGE_CONTENT,
    "section_level_duplication": RewriteCategory.MERGE_CONTENT,
    "formatting_inefficiency": RewriteCategory.MERGE_CONTENT,
    "flow_breaks": RewriteCategory.GENERIC,
    "irrelevant_content": RewriteCategory.DELETE_CONTENT,
    "structural_misfit": RewriteCategory.SPLIT_CONTENT,
    "image_detection": RewriteCategory.IMAGE_OPTIMIZATION,
    "table_padding": RewriteCategory.GENERIC,
}


@dataclass
class RewriteRequest:
    request_id: str
    document_id: str
    section_id: str
    paragraph_id: str
    sentence_id: str
    issue_id: str
    issue_type: str
    category: RewriteCategory
    original_text: str
    section: dict[str, Any]
    issue: dict[str, Any]
    llm_config: dict[str, Any]
    merge_paragraph_ids: list[str] = field(default_factory=list)
    action: str = "replace_text"
    apply_mode: str = "replace_paragraph"
    checklist_rule: str = ""
    temperature: float = 0.2
    max_tokens: int = 4000


@dataclass
class LlmJsonPayload:
    before: str
    after: str
    reason: str
    rule_triggered: str
    confidence: float
    changes: list[dict[str, str]] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: dict[str, Any], *, original: str) -> "LlmJsonPayload":
        before = str(data.get("before") or original or "").strip()
        after = str(data.get("after") or data.get("final_solution") or data.get("rewritten_text") or "").strip()
        changes_raw = data.get("changes") if isinstance(data.get("changes"), list) else []
        changes: list[dict[str, str]] = []
        for item in changes_raw:
            if not isinstance(item, dict):
                continue
            changes.append(
                {
                    "type": str(item.get("type") or ""),
                    "before": str(item.get("before") or ""),
                    "after": str(item.get("after") or ""),
                }
            )
        try:
            confidence = float(data.get("confidence") or 0.0)
        except (TypeError, ValueError):
            confidence = 0.0
        return cls(
            before=before or original,
            after=after,
            reason=str(data.get("reason") or "").strip(),
            rule_triggered=str(data.get("ruleTriggered") or data.get("rule_triggered") or "").strip(),
            confidence=max(0.0, min(1.0, confidence)),
            changes=changes,
        )


@dataclass
class ValidationReport:
    passed: bool
    rule_ok: bool = True
    semantic_ok: bool = True
    compliance_ok: bool = True
    json_ok: bool = True
    reviewer_ok: bool = True
    semantic_score: float = 0.0
    compliance_score: float = 0.0
    reviewer_score: float = 0.0
    meaning_score: float = 0.0
    overall_rewrite_score: float = 0.0
    failures: list[str] = field(default_factory=list)
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class RewriteDiagnostics:
    request_id: str
    document_id: str = ""
    section_id: str = ""
    paragraph_id: str = ""
    sentence_id: str = ""
    rewrite_category: str = ""
    llm_called: bool = False
    provider: str = ""
    model: str = ""
    endpoint: str = ""
    deployment: str = ""
    authentication: str = ""
    prompt_generated: bool = False
    prompt_length: int = 0
    prompt_hash: str = ""
    prompt_tokens: int = 0
    completion_tokens: int = 0
    temperature: float = 0.2
    max_tokens: int = 0
    request_timestamp: str = ""
    response_timestamp: str = ""
    latency_ms: float = 0.0
    json_parsing: str = ""
    rule_validation: str = ""
    meaning_score: float = 0.0
    compliance_score: float = 0.0
    reviewer_score: float = 0.0
    semantic_score: float = 0.0
    retry_count: int = 0
    fallback_triggered: bool = False
    fallback_reason: str = ""
    fallback_exception: str = ""
    fallback_strategy: str = ""
    final_status: str = ""
    failed_stage: str = ""
    issues: list[dict[str, str]] = field(default_factory=list)
    quality: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class RewriteResult:
    status: FinalStatus
    original_text: str
    optimized_text: str
    reason: str
    confidence: float
    action: str
    apply_mode: str
    target_paragraph_id: str
    section_id: str
    section_title: str
    issue_id: str
    issue_type: str
    merge_paragraph_ids: list[str]
    diagnostics: RewriteDiagnostics
    validation: ValidationReport
    fallback: bool = False
    used_llm: bool = False
    rule_triggered: str = ""
    changes: list[dict[str, str]] = field(default_factory=list)

    @property
    def is_ui_acceptable(self) -> bool:
        return self.status in {FinalStatus.ACCEPTED, FinalStatus.FALLBACK} and bool(self.optimized_text)


@dataclass
class HealthComponent:
    name: str
    status: str  # PASS | FAIL | SKIP
    detail: str = ""
    suggested_fix: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class HealthCheckReport:
    components: list[HealthComponent]
    overall_status: str
    health_score: int
    timestamp: str
    llm: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "components": [c.to_dict() for c in self.components],
            "overall_status": self.overall_status,
            "health_score": self.health_score,
            "timestamp": self.timestamp,
            "llm": self.llm,
            "report_text": self.format_text(),
        }

    def format_text(self) -> str:
        lines = [
            "========================================",
            "GxP DOCX AI Rewrite Health Check",
            "========================================",
            "",
        ]
        width = max((len(c.name) for c in self.components), default=12)
        for comp in self.components:
            dots = "." * max(2, width - len(comp.name) + 2)
            lines.append(f"{comp.name} {dots} {comp.status}")
            if comp.status == "FAIL" and comp.detail:
                lines.append(f"  Reason: {comp.detail}")
                if comp.suggested_fix:
                    lines.append(f"  Suggested Fix: {comp.suggested_fix}")
        lines.extend(
            [
                "",
                f"Overall Status: {self.overall_status}",
                f"Health Score: {self.health_score}/100",
                "========================================",
            ]
        )
        return "\n".join(lines)
