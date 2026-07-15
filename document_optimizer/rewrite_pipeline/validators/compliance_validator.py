"""Compliance validator — never drop required GxP content."""
from __future__ import annotations

import re
from typing import Any

_COMPLIANCE_CUES = re.compile(
    r"\b("
    r"warning|caution|note|shall|must|responsibility|responsible|approval|approved|"
    r"validation|validated|revision history|cfr|gmp|gdp|do not|shall not|must not|"
    r"record|retain|document|verify|ensure"
    r")\b",
    re.IGNORECASE,
)

_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+")


def _sentences(text: str) -> list[str]:
    parts = [part.strip() for part in _SENTENCE_SPLIT.split(str(text or "").strip()) if part.strip()]
    return parts or ([str(text).strip()] if str(text or "").strip() else [])


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip().lower()


def validate_compliance(original: str, rewritten: str, *, category: str = "") -> dict[str, Any]:
    failures: list[str] = []
    original = str(original or "")
    rewritten = str(rewritten or "")

    if category == "delete_content":
        # Deletion must not remove compliance-heavy sentences unless explicitly irrelevant.
        if _COMPLIANCE_CUES.search(original) and not rewritten.strip():
            failures.append("Compliance-sensitive content cannot be deleted")
            return {"ok": False, "score": 0.0, "failures": failures, "details": {}}

    orig_sentences = _sentences(original)
    compliance_sentences = [s for s in orig_sentences if _COMPLIANCE_CUES.search(s)]
    rewritten_norm = _norm(rewritten)
    missing = []
    for sentence in compliance_sentences:
        # Require substantial token overlap for each compliance sentence.
        words = [w for w in re.findall(r"[a-z0-9]+", _norm(sentence)) if len(w) > 3]
        if not words:
            continue
        hits = sum(1 for w in words if w in rewritten_norm)
        if hits < max(2, int(len(words) * 0.5)):
            missing.append(sentence[:120])
    if missing and category != "delete_content":
        failures.append("Compliance sentences weakened or removed")

    # Word retention for imperative responsibilities ("to record", "shall provide", etc.)
    responsibility_markers = re.findall(
        r"\b(?:responsible(?:\s+for)?|shall|must|to\s+(?:record|provide|initiate|verify|ensure))\b.{0,40}",
        original,
        flags=re.IGNORECASE,
    )
    lost_markers = []
    for marker in responsibility_markers:
        key = _norm(marker)[:24]
        if key and key not in rewritten_norm and category not in {"merge_content", "simplify_language"}:
            # merges may rephrase slightly — check core verb
            verbs = re.findall(r"\b(?:record|provide|initiate|verify|ensure|approve|validate)\b", marker, flags=re.I)
            if verbs and not any(v.lower() in rewritten_norm for v in verbs):
                lost_markers.append(marker[:80])
    if lost_markers:
        failures.append("Responsibility / mandatory instruction cues removed")

    score = 1.0
    if failures:
        score = max(0.0, 1.0 - (0.25 * len(failures)))
    if compliance_sentences and not failures:
        score = 1.0
    elif not compliance_sentences:
        score = 0.95

    return {
        "ok": not failures,
        "score": round(score, 4),
        "failures": failures,
        "details": {
            "compliance_sentence_count": len(compliance_sentences),
            "missing_samples": missing[:3],
            "lost_markers": lost_markers[:3],
        },
    }
