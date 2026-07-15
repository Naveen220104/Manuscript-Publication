"""Development session endpoints (no DMS). Active only when DEVELOPMENT_SESSION_MODE=true."""
from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, HTTPException

from optimization_session import OptimizationSessionStore

logger = logging.getLogger(__name__)

DEVELOPMENT_SESSION_MESSAGE = "Development Session Mode"
DEVELOPMENT_SESSION_BANNER = (
    "Repository creation is temporarily bypassed. Processing uploaded document directly."
)


def create_dev_session_router(
    *,
    store: OptimizationSessionStore,
    is_enabled,
) -> APIRouter:
    router = APIRouter(prefix="/dev-session", tags=["dev-session"])

    @router.get("/config")
    def dev_session_config() -> dict[str, Any]:
        enabled = bool(is_enabled())
        return {
            "development_session_mode": enabled,
            "message": DEVELOPMENT_SESSION_MESSAGE if enabled else None,
            "banner": DEVELOPMENT_SESSION_BANNER if enabled else None,
            "bypass": {
                "repository_creation": enabled,
                "embedding_generation": enabled,
                "vector_indexing": enabled,
                "repository_sync": enabled,
                "dms_authentication": enabled,
                "scheduler": enabled,
            },
        }

    @router.get("")
    def list_dev_sessions() -> dict[str, Any]:
        if not is_enabled():
            raise HTTPException(status_code=404, detail="Development session mode is disabled.")
        sessions = store.list_sessions()
        return {"sessions": sessions, "count": len(sessions)}

    @router.get("/{session_id}")
    def get_dev_session(session_id: str) -> dict[str, Any]:
        if not is_enabled():
            raise HTTPException(status_code=404, detail="Development session mode is disabled.")
        session = store.get(session_id)
        if session is None:
            raise HTTPException(status_code=404, detail="Development session not found.")
        return session.to_dict()

    return router
