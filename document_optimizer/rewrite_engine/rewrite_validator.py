"""Validate that an LLM rewrite is a meaningful change, not an echo."""
from __future__ import annotations

import re
from difflib import SequenceMatcher

_WS = re.compile(r"\s+")
_NON_ALNUM = re.compile(r"[^a-z0-9]+", re.IGNORECASE)
_PUNCT = re.compile(r"[^\w\s]+", re.UNICODE)


def normalize_whitespace(text: str) -> str:
    return _WS.sub(" ", str(text or "")).strip()


def normalize_casefold(text: str) -> str:
    return normalize_whitespace(text).casefold()


def normalize_alnum(text: str) -> str:
    return _NON_ALNUM.sub("", normalize_casefold(text))


def strip_punctuation(text: str) -> str:
    return normalize_whitespace(_PUNCT.sub("", str(text or "")))


def text_similarity(original: str, rewritten: str) -> float:
    left = normalize_casefold(original)
    right = normalize_casefold(rewritten)
    if not left and not right:
        return 1.0
    if not left or not right:
        return 0.0
    return SequenceMatcher(a=left, b=right, autojunk=False).ratio()


def is_echo_or_trivial_change(original: str, rewritten: str, *, similarity_threshold: float = 0.95) -> bool:
    """
    True when rewritten is effectively identical to original:
    - empty either side
    - similarity above threshold
    - only whitespace / punctuation / capitalization changed
    """
    before = str(original or "").strip()
    after = str(rewritten or "").strip()
    if not before or not after:
        return True

    if normalize_whitespace(before) == normalize_whitespace(after):
        return True
    if normalize_casefold(before) == normalize_casefold(after):
        return True
    if strip_punctuation(before).casefold() == strip_punctuation(after).casefold():
        return True
    if normalize_alnum(before) == normalize_alnum(after):
        return True
    if text_similarity(before, after) > similarity_threshold:
        return True
    return False


def is_meaningful_rewrite(original: str, rewritten: str, *, similarity_threshold: float = 0.95) -> bool:
    return not is_echo_or_trivial_change(
        original,
        rewritten,
        similarity_threshold=similarity_threshold,
    )


def classify_rewrite(original: str, rewritten: str, *, similarity_threshold: float = 0.95) -> str:
    """
    Return:
      - "ok" when the rewrite is meaningful
      - "NO_CHANGE" when the model echoed / declared no change
      - "NO_MEANINGFUL_REWRITE" when text differs only trivially
    """
    after = str(rewritten or "").strip()
    if not after or after.upper() == "NO_CHANGE":
        return "NO_CHANGE"
    if is_echo_or_trivial_change(original, after, similarity_threshold=similarity_threshold):
        return "NO_MEANINGFUL_REWRITE"
    return "ok"
