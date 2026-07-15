"""Semantic similarity validator using MiniLM when available."""
from __future__ import annotations

import logging
import re
from typing import Any

logger = logging.getLogger("rewrite_pipeline.semantic")


def _token_overlap_score(original: str, rewritten: str) -> float:
    stop = {
        "a", "an", "the", "and", "or", "to", "of", "in", "on", "for", "with", "by", "is", "are", "be", "shall", "must",
    }
    def toks(text: str) -> set[str]:
        return {
            token
            for token in re.findall(r"[a-z0-9]+", str(text or "").lower())
            if len(token) > 2 and token not in stop
        }

    a = toks(original)
    b = toks(rewritten)
    if not a:
        return 1.0
    if not b:
        return 0.0
    return len(a & b) / len(a)


def _embedding_cosine(original: str, rewritten: str) -> float | None:
    try:
        from analyzer import _load_sentence_transformer
        import numpy as np

        model = _load_sentence_transformer(local_files_only=True)
        if model is None:
            return None
        vectors = model.encode([str(original or ""), str(rewritten or "")], normalize_embeddings=True)
        score = float(np.dot(vectors[0], vectors[1]))
        return max(0.0, min(1.0, score))
    except Exception as exc:
        logger.debug("Embedding similarity unavailable: %s", exc)
        return None


def _content_keyword_score(original: str, rewritten: str) -> float:
    stop = {
        "a", "an", "the", "and", "or", "to", "of", "in", "on", "for", "with", "by", "is", "are", "be", "shall", "must",
        "that", "this", "it", "important", "note", "required", "carefully", "prior", "proceeding", "please",
    }
    def keywords(text: str) -> set[str]:
        return {
            token
            for token in re.findall(r"[a-z0-9]+", str(text or "").lower())
            if len(token) > 3 and token not in stop
        }

    a = keywords(original)
    b = keywords(rewritten)
    if not a:
        return 1.0
    if not b:
        return 0.0
    return len(a & b) / len(a)


def validate_semantic(
    original: str,
    rewritten: str,
    *,
    min_score: float = 0.82,
    category: str = "",
) -> dict[str, Any]:
    if category == "delete_content" and not str(rewritten or "").strip():
        return {"ok": True, "score": 1.0, "method": "delete", "failures": []}

    simplify_like = category in {
        "simplify_language",
        "reduce_redundancy",
        "edit_sentence",
        "improve_gxp_language",
        "generic",
    }
    effective_min = min(float(min_score), 0.62) if simplify_like else float(min_score)

    embedding = _embedding_cosine(original, rewritten)
    overlap = _token_overlap_score(original, rewritten)
    content = _content_keyword_score(original, rewritten)
    if embedding is None:
        score = max(overlap, content)
        method = "token_overlap+content"
        if simplify_like:
            effective_min = min(effective_min, 0.55)
    else:
        score = (0.8 * embedding) + (0.2 * max(overlap, content))
        method = "embedding+content"

    failures: list[str] = []
    if score < effective_min:
        failures.append(
            f"Semantic similarity {score:.3f} below threshold {effective_min:.3f} ({method})"
        )
    return {
        "ok": not failures,
        "score": round(score, 4),
        "embedding_score": None if embedding is None else round(embedding, 4),
        "overlap_score": round(overlap, 4),
        "content_score": round(content, 4),
        "method": method,
        "failures": failures,
    }
