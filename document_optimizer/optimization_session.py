"""Temporary in-memory optimization sessions for development (no DMS)."""
from __future__ import annotations

import copy
import json
import threading
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _extract_image_refs(issues: list[dict[str, Any]]) -> list[dict[str, Any]]:
    images: list[dict[str, Any]] = []
    for issue in issues:
        for key in ("evidence_images", "solution_images"):
            for image in issue.get(key) or []:
                if isinstance(image, dict):
                    images.append(copy.deepcopy(image))
    return images


@dataclass
class OptimizationSession:
    """Temporary session for Document Optimizer development without DMS."""

    session_id: str
    run_id: str
    filename: str
    upload_path: str
    parsed_document: list[dict[str, Any]] = field(default_factory=list)
    extracted_images: list[dict[str, Any]] = field(default_factory=list)
    checklist: list[dict[str, Any]] = field(default_factory=list)
    issues: list[dict[str, Any]] = field(default_factory=list)
    optimization_state: str = "parsed"
    rewrite_session_id: str | None = None
    rewrite_suggestions: list[dict[str, Any]] = field(default_factory=list)
    preview_document: dict[str, Any] = field(default_factory=dict)
    audit_log: list[dict[str, Any]] = field(default_factory=list)
    created_at: str = field(default_factory=_utc_now)
    updated_at: str = field(default_factory=_utc_now)
    development_mode: bool = True

    def touch(self, *, state: str | None = None) -> None:
        if state:
            self.optimization_state = state
        self.updated_at = _utc_now()

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "OptimizationSession":
        return cls(**{key: payload.get(key) for key in cls.__dataclass_fields__})


class OptimizationSessionStore:
    """In-memory registry with optional JSON snapshot under reports/{run_id}/."""

    def __init__(self, report_dir: Path) -> None:
        self._report_dir = report_dir
        self._sessions: dict[str, OptimizationSession] = {}
        self._lock = threading.Lock()

    def _snapshot_path(self, run_id: str) -> Path:
        return self._report_dir / run_id / "dev_session.json"

    def create_from_analysis(
        self,
        *,
        run_id: str,
        filename: str,
        upload_path: Path,
        located_text: list[dict[str, Any]],
        issues: list[dict[str, Any]],
        checklist: list[dict[str, Any]],
    ) -> OptimizationSession:
        session = OptimizationSession(
            session_id=run_id,
            run_id=run_id,
            filename=filename,
            upload_path=str(upload_path),
            parsed_document=copy.deepcopy(located_text),
            extracted_images=_extract_image_refs(issues),
            checklist=copy.deepcopy(checklist),
            issues=copy.deepcopy(issues),
            optimization_state="analyzed",
            development_mode=True,
        )
        with self._lock:
            self._sessions[run_id] = session
            self._persist(session)
        return session

    def get(self, session_id: str) -> OptimizationSession | None:
        with self._lock:
            session = self._sessions.get(session_id)
            if session is not None:
                return session
        snapshot = self._snapshot_path(session_id)
        if not snapshot.is_file():
            return None
        try:
            payload = json.loads(snapshot.read_text(encoding="utf-8"))
            session = OptimizationSession.from_dict(payload)
        except (OSError, ValueError, TypeError):
            return None
        with self._lock:
            self._sessions[session_id] = session
        return session

    def link_rewrite_session(
        self,
        run_id: str,
        *,
        rewrite_session_id: str,
        preview_document: dict[str, Any] | None = None,
        suggestions: list[dict[str, Any]] | None = None,
    ) -> OptimizationSession | None:
        session = self.get(run_id)
        if session is None:
            return None
        session.rewrite_session_id = rewrite_session_id
        if preview_document is not None:
            session.preview_document = copy.deepcopy(preview_document)
        if suggestions is not None:
            # Legacy field kept for schema compatibility only — Interactive Review
            # reads RewriteSession.llm_suggestions exclusively.
            session.rewrite_suggestions = []
            _ = suggestions
        else:
            session.rewrite_suggestions = []
        session.touch(state="rewrite_active")
        with self._lock:
            self._sessions[run_id] = session
            self._persist(session)
        return session

    def update_preview(self, run_id: str, preview_document: dict[str, Any], audit_log: list[dict[str, Any]] | None = None) -> None:
        session = self.get(run_id)
        if session is None:
            return
        session.preview_document = copy.deepcopy(preview_document)
        if audit_log is not None:
            session.audit_log = copy.deepcopy(audit_log)
        session.touch(state="rewrite_active")
        with self._lock:
            self._sessions[run_id] = session
            self._persist(session)

    def mark_exported(self, run_id: str) -> None:
        session = self.get(run_id)
        if session is None:
            return
        session.touch(state="exported")
        with self._lock:
            self._sessions[run_id] = session
            self._persist(session)

    def list_sessions(self) -> list[dict[str, Any]]:
        with self._lock:
            return [session.to_dict() for session in self._sessions.values()]

    def _persist(self, session: OptimizationSession) -> None:
        path = self._snapshot_path(session.run_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(session.to_dict(), ensure_ascii=True, indent=2), encoding="utf-8")
