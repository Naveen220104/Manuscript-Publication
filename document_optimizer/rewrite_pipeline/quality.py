"""Rewrite quality metrics."""
from __future__ import annotations

import re
from typing import Any

_PASSIVE_RE = re.compile(
    r"\b(?:is|are|was|were|be|been|being)\s+\w+(?:ed|en)\b",
    re.IGNORECASE,
)


def _words(text: str) -> list[str]:
    return re.findall(r"[A-Za-z0-9']+", str(text or ""))


def _sentences(text: str) -> list[str]:
    parts = re.split(r"(?<=[.!?])\s+", str(text or "").strip())
    return [p for p in parts if p.strip()]


def analyze_quality(
    original: str,
    rewritten: str,
    *,
    meaning_score: float,
    compliance_score: float,
) -> dict[str, Any]:
    ow, rw = _words(original), _words(rewritten)
    os_, rs = _sentences(original), _sentences(rewritten)
    op = len(_PASSIVE_RE.findall(original))
    rp = len(_PASSIVE_RE.findall(rewritten))
    word_reduction = max(0, len(ow) - len(rw))
    sentence_reduction = max(0, len(os_) - len(rs))
    passive_reduction = max(0, op - rp)
    # crude duplicate ratio via repeated bigrams
    def bigrams(words: list[str]) -> set[tuple[str, str]]:
        return {(words[i].lower(), words[i + 1].lower()) for i in range(len(words) - 1)}

    ob, rb = bigrams(ow), bigrams(rw)
    duplicate_reduction = max(0, len(ob) - len(rb)) if ob else 0
    readability_improvement = round(min(100.0, (word_reduction * 2) + (passive_reduction * 5)), 2)
    grammar_improvement = round(min(100.0, passive_reduction * 10 + (5 if word_reduction else 0)), 2)
    overall = round(
        (
            float(meaning_score) * 40
            + float(compliance_score) * 40
            + min(1.0, readability_improvement / 100) * 20
        ),
        2,
    )
    return {
        "readability_improvement": readability_improvement,
        "passive_voice_reduction": passive_reduction,
        "word_reduction": word_reduction,
        "sentence_reduction": sentence_reduction,
        "duplicate_reduction": duplicate_reduction,
        "grammar_improvement": grammar_improvement,
        "meaning_preservation_score": round(float(meaning_score) * 100, 2),
        "compliance_score": round(float(compliance_score) * 100, 2),
        "overall_rewrite_score": overall,
    }
