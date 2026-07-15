"""Structured rewrite pipeline tracing — never silent."""
from __future__ import annotations

import hashlib
import logging
import time
import uuid
from datetime import datetime, timezone
from typing import Any

logger = logging.getLogger("rewrite_pipeline.trace")


def new_request_id() -> str:
    return uuid.uuid4().hex[:16]


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def prompt_hash(text: str) -> str:
    return hashlib.sha256(str(text or "").encode("utf-8")).hexdigest()[:16]


class RewriteTrace:
    """Accumulates Phase-1 structured fields for one rewrite attempt."""

    def __init__(self, request_id: str | None = None) -> None:
        self.request_id = request_id or new_request_id()
        self.started = time.perf_counter()
        self.events: list[dict[str, Any]] = []
        self.fields: dict[str, Any] = {"request_id": self.request_id}

    def set(self, **kwargs: Any) -> None:
        self.fields.update(kwargs)

    def event(self, stage: str, status: str, **kwargs: Any) -> None:
        payload = {
            "request_id": self.request_id,
            "stage": stage,
            "status": status,
            "timestamp": utc_now_iso(),
            **kwargs,
        }
        self.events.append(payload)
        level = logging.ERROR if status in {"fail", "blocked", "error"} else logging.INFO
        logger.log(
            level,
            "rewrite_trace request_id=%s stage=%s status=%s detail=%s",
            self.request_id,
            stage,
            status,
            {k: v for k, v in kwargs.items() if k not in {"prompt"}},
        )

    def fail_stage(self, stage: str, *, component: str, root_cause: str, suggested_fix: str) -> None:
        self.event(
            stage,
            "fail",
            component=component,
            root_cause=root_cause,
            suggested_fix=suggested_fix,
            recommended_action="Stop silent continuation; fix component then retry.",
        )

    def elapsed_ms(self) -> float:
        return round((time.perf_counter() - self.started) * 1000.0, 2)

    def snapshot(self) -> dict[str, Any]:
        return {
            **self.fields,
            "duration_ms": self.elapsed_ms(),
            "events": list(self.events),
        }
