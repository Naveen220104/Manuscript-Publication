"""Strict JSON parser for rewrite LLM responses."""
from __future__ import annotations

import json
import re
from typing import Any


class JsonParseError(ValueError):
    pass


_REQUIRED_KEYS = ("before", "after", "reason")


def parse_rewrite_json(raw_text: str) -> dict[str, Any]:
    text = str(raw_text or "").strip()
    if not text:
        raise JsonParseError("Empty LLM response")

    # Strip accidental markdown fences.
    fence = re.search(r"```(?:json)?\s*([\s\S]*?)```", text, flags=re.IGNORECASE)
    if fence:
        text = fence.group(1).strip()

    candidate = text
    if not candidate.startswith("{"):
        start = candidate.find("{")
        end = candidate.rfind("}")
        if start >= 0 and end > start:
            candidate = candidate[start : end + 1]
        else:
            raise JsonParseError("Response is not JSON object")

    try:
        data = json.loads(candidate)
    except json.JSONDecodeError as exc:
        raise JsonParseError(f"Malformed JSON: {exc}") from exc

    if not isinstance(data, dict):
        raise JsonParseError("JSON root must be an object")

    # Accept alternate keys then normalize.
    if "after" not in data and data.get("final_solution"):
        data["after"] = data.get("final_solution")
    if "ruleTriggered" not in data and data.get("rule_triggered"):
        data["ruleTriggered"] = data.get("rule_triggered")

    missing = [key for key in _REQUIRED_KEYS if key not in data]
    if missing:
        # Soft-fill before from empty if only after present — still require after.
        if "after" in missing:
            raise JsonParseError(f"Missing required keys: {', '.join(missing)}")
        for key in missing:
            data.setdefault(key, "")

    if not str(data.get("after") or "").strip() and str(data.get("before") or "").strip():
        # Empty after only valid for explicit delete — still parseable.
        pass

    if "confidence" not in data:
        data["confidence"] = 0.5
    if "changes" not in data or not isinstance(data.get("changes"), list):
        data["changes"] = []
    if "ruleTriggered" not in data:
        data["ruleTriggered"] = ""
    return data


def parse_reviewer_json(raw_text: str) -> dict[str, Any]:
    text = str(raw_text or "").strip()
    fence = re.search(r"```(?:json)?\s*([\s\S]*?)```", text, flags=re.IGNORECASE)
    if fence:
        text = fence.group(1).strip()
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        raise JsonParseError("Reviewer response is not JSON")
    data = json.loads(text[start : end + 1])
    if not isinstance(data, dict):
        raise JsonParseError("Reviewer JSON must be an object")
    try:
        score = float(data.get("score") or 0)
    except (TypeError, ValueError):
        score = 0.0
    accept = bool(data.get("accept"))
    issues = data.get("issues") if isinstance(data.get("issues"), list) else []
    return {
        "score": max(0.0, min(100.0, score)),
        "accept": accept,
        "issues": [str(item) for item in issues],
        "summary": str(data.get("summary") or ""),
    }
