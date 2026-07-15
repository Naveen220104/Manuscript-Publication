from __future__ import annotations

import copy
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class RewriteSession:
    session_id: str
    run_id: str
    filename: str
    original_document: dict[str, Any]
    section_map: list[dict[str, Any]]
    selected_checklist_items: list[dict[str, Any]]
    selected_section_ids: list[str]
    issue_to_sections: dict[str, list[str]]
    selected_section_id: str | None = None
    # User-facing actionable suggestions only (pending / accepted / rejected).
    llm_suggestions: list[dict[str, Any]] = field(default_factory=list)
    # Developer-only failed rewrite diagnostics (never shown in checklist/workspace cards).
    failed_suggestions: list[dict[str, Any]] = field(default_factory=list)
    accepted_changes: list[dict[str, Any]] = field(default_factory=list)
    rejected_changes: list[dict[str, Any]] = field(default_factory=list)
    preview_document: dict[str, Any] = field(default_factory=dict)
    audit_log: list[dict[str, Any]] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)
    created_at: str = field(default_factory=_utc_now)
    updated_at: str = field(default_factory=_utc_now)
    suggestions_generated: bool = False

    def touch(self) -> None:
        self.updated_at = _utc_now()

    @property
    def validated_suggestions(self) -> list[dict[str, Any]]:
        return list(self.llm_suggestions or [])

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        # Alias for API clarity; same list as llm_suggestions (validated only).
        payload["validated_suggestions"] = list(self.llm_suggestions or [])
        return payload

    def to_user_dict(self) -> dict[str, Any]:
        """Session payload for Interactive Rewrite Workspace (no failed cards)."""
        payload = self.to_dict()
        payload.pop("failed_suggestions", None)
        payload["validated_suggestions"] = list(self.llm_suggestions or [])
        payload["suggestion_count"] = len(self.llm_suggestions or [])
        payload["failed_suggestion_count"] = len(self.failed_suggestions or [])
        return payload

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "RewriteSession":
        known = {key: payload.get(key) for key in cls.__dataclass_fields__}
        # Prefer explicit validated_suggestions if present and llm_suggestions empty.
        if not known.get("llm_suggestions") and payload.get("validated_suggestions"):
            known["llm_suggestions"] = list(payload.get("validated_suggestions") or [])
        if known.get("failed_suggestions") is None or not isinstance(known.get("failed_suggestions"), list):
            known["failed_suggestions"] = []
        if not isinstance(known.get("llm_suggestions"), list):
            known["llm_suggestions"] = list(known.get("llm_suggestions") or [])
        return cls(**{key: value for key, value in known.items() if key in cls.__dataclass_fields__})

    def ensure_preview(self) -> dict[str, Any]:
        if not self.preview_document:
            self.preview_document = copy.deepcopy(self.original_document)
        return self.preview_document
