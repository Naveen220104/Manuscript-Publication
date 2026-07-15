from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from rewrite_engine.optimization_result import suggestion_texts
from rewrite_engine.rewrite_session import RewriteSession

logger = logging.getLogger(__name__)


def log_decision(
    session: RewriteSession,
    *,
    suggestion: dict[str, Any],
    decision: str,
    user_id: str | None = None,
) -> dict[str, Any]:
    original_text, optimized_text = suggestion_texts(suggestion)
    entry = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "section_id": suggestion.get("section_id"),
        "section_title": suggestion.get("section_title"),
        "suggestion_id": suggestion.get("suggestion_id"),
        "action": suggestion.get("action"),
        "reason": suggestion.get("reason"),
        "user_decision": decision,
        "original_text": original_text,
        "optimized_text": optimized_text,
        "old_text": original_text,
        "new_text": optimized_text,
        "user_id": user_id or "portal-user",
    }
    session.audit_log.append(entry)
    session.touch()
    logger.info(
        "Audit decision %s for suggestion %s in section %s",
        decision,
        entry["suggestion_id"],
        entry["section_id"],
    )
    return entry
