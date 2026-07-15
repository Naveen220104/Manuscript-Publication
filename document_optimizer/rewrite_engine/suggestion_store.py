from __future__ import annotations

import json
import logging
import os
import tempfile
import time
from pathlib import Path
from typing import Any

from rewrite_engine.rewrite_session import RewriteSession

logger = logging.getLogger(__name__)


class SuggestionStore:
    def __init__(self, base_dir: Path) -> None:
        self.base_dir = base_dir
        self.base_dir.mkdir(parents=True, exist_ok=True)

    def _session_path(self, session_id: str) -> Path:
        return self.base_dir / f"{session_id}.json"

    def save(self, session: RewriteSession) -> None:
        path = self._session_path(session.session_id)
        payload = json.dumps(session.to_dict(), indent=2, ensure_ascii=False)
        # Atomic replace avoids empty/partial JSON reads during concurrent media requests.
        fd, tmp_name = tempfile.mkstemp(prefix=f".{session.session_id}.", suffix=".tmp", dir=str(self.base_dir))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, path)
        except Exception:
            with contextlib_suppress():
                Path(tmp_name).unlink(missing_ok=True)
            raise
        logger.debug("Saved rewrite session %s", session.session_id)

    def load(self, session_id: str) -> RewriteSession:
        path = self._session_path(session_id)
        if not path.exists():
            raise FileNotFoundError(f"Rewrite session '{session_id}' was not found.")
        last_error: Exception | None = None
        for attempt in range(6):
            try:
                text = path.read_text(encoding="utf-8").strip()
                if not text:
                    raise json.JSONDecodeError("Expecting value", text, 0)
                payload = json.loads(text)
                return RewriteSession.from_dict(payload)
            except (json.JSONDecodeError, OSError) as exc:
                last_error = exc
                time.sleep(0.03 * (attempt + 1))
        raise FileNotFoundError(
            f"Rewrite session '{session_id}' could not be read (busy or corrupt)."
        ) from last_error

    def exists(self, session_id: str) -> bool:
        return self._session_path(session_id).exists()

    def list_sessions(self) -> list[dict[str, Any]]:
        sessions: list[dict[str, Any]] = []
        for path in sorted(self.base_dir.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                continue
            if isinstance(payload, dict) and payload.get("session_id"):
                sessions.append(payload)
        return sessions


class contextlib_suppress:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return True
