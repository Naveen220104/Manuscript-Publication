"""Canonical optimization output shared by dialog, accept handler, preview, and export."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass
class OptimizationResult:
    """Single optimization output for one checklist issue in one section."""

    action: str
    original_text: str
    optimized_text: str
    reason: str
    confidence: float
    target_paragraph_id: str
    section_id: str
    section_title: str
    issue_id: str
    issue_type: str
    apply_mode: str = "replace_paragraph"
    merge_paragraph_ids: list[str] = field(default_factory=list)
    insertion_position: int | None = None
    status: str = "pending"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "OptimizationResult":
        known = {key: payload.get(key) for key in cls.__dataclass_fields__}
        return cls(**{key: value for key, value in known.items() if value is not None or key in payload})

    def to_suggestion_dict(self, suggestion_id: str) -> dict[str, Any]:
        """Serialize for session storage, dialog, accept handler, and export."""
        payload = self.to_dict()
        payload.update(
            {
                "suggestion_id": suggestion_id,
                "old_text": self.original_text,
                "new_text": self.optimized_text,
                "before_text": self.original_text,
                "after_text": self.optimized_text,
                # Canonical review fields — popup must read these, never regenerate.
                "rewritten_text": self.optimized_text,
                "rewrite_reason": self.reason,
                "checklist_rule": self.issue_type.replace("_", " "),
                "confidence": self.confidence,
                "confidence_score": self.confidence,
                "optimization_result": self.to_dict(),
            }
        )
        return payload


def suggestion_texts(suggestion: dict[str, Any]) -> tuple[str, str]:
    """Read canonical original/optimized text from a suggestion or embedded result."""
    embedded = suggestion.get("optimization_result")
    if isinstance(embedded, dict):
        original = str(embedded.get("original_text") or "").strip()
        optimized = str(embedded.get("optimized_text") or "").strip()
        if original or optimized:
            return original, optimized

    original = str(
        suggestion.get("original_text")
        or suggestion.get("old_text")
        or suggestion.get("before_text")
        or ""
    ).strip()
    optimized = str(
        suggestion.get("rewritten_text")
        or suggestion.get("optimized_text")
        or suggestion.get("new_text")
        or suggestion.get("after_text")
        or ""
    ).strip()
    return original, optimized


def suggestion_apply_mode(suggestion: dict[str, Any]) -> str:
    embedded = suggestion.get("optimization_result")
    if isinstance(embedded, dict) and embedded.get("apply_mode"):
        return str(embedded["apply_mode"])
    return str(suggestion.get("apply_mode") or "replace_paragraph")
