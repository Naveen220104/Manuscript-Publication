"""Runtime helpers for standalone document_optimizer."""
from __future__ import annotations

import os
from typing import Any


def is_development_session_mode(settings: Any = None) -> bool:
    if settings is not None and getattr(settings, "development_session_mode", False):
        return True
    return str(os.getenv("DEVELOPMENT_SESSION_MODE", "")).strip().lower() in {"1", "true", "yes", "on"}
