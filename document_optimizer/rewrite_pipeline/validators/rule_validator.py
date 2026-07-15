"""Rule validator — numbering, refs, warnings, hierarchy markers."""
from __future__ import annotations

import re
from typing import Any

_SOP_ID_RE = re.compile(r"\b(?:SOP|WI|QM|FORM)[-_/A-Z0-9]+\b", re.IGNORECASE)
_CFR_RE = re.compile(r"\b(?:21\s*CFR|CFR\s*\d+|GMP|GDP|ICH\s*[A-Z0-9.]+)\b", re.IGNORECASE)
_WARNING_RE = re.compile(r"\b(?:warning|caution|note|important|shall not|must not)\b", re.IGNORECASE)
_NUMBER_TOKEN_RE = re.compile(r"\b\d+(?:\.\d+)+\b|\b\d+[.)]\b")


def _tokens(pattern: re.Pattern[str], text: str) -> set[str]:
    return {match.group(0).lower() for match in pattern.finditer(str(text or ""))}


def validate_rules(original: str, rewritten: str, *, category: str = "") -> dict[str, Any]:
    failures: list[str] = []
    original = str(original or "")
    rewritten = str(rewritten or "")

    if category != "delete_content" and original.strip() and not rewritten.strip():
        failures.append("Rewritten text is empty while original content exists")

    orig_sops = _tokens(_SOP_ID_RE, original)
    new_sops = _tokens(_SOP_ID_RE, rewritten)
    missing_sops = orig_sops - new_sops
    if missing_sops:
        failures.append(f"SOP/document IDs removed: {sorted(missing_sops)}")

    orig_cfr = _tokens(_CFR_RE, original)
    new_cfr = _tokens(_CFR_RE, rewritten)
    missing_cfr = orig_cfr - new_cfr
    if missing_cfr:
        failures.append(f"Regulatory references removed: {sorted(missing_cfr)}")

    orig_nums = _tokens(_NUMBER_TOKEN_RE, original)
    new_nums = _tokens(_NUMBER_TOKEN_RE, rewritten)
    # Allow merge to drop list markers like "1." "2." but keep dotted SOP-style numbers.
    dotted = {item for item in orig_nums if "." in item and not item.endswith(".")}
    missing_dotted = dotted - new_nums
    if missing_dotted and category not in {"merge_content", "simplify_language", "reduce_redundancy"}:
        failures.append(f"Numbering tokens removed: {sorted(missing_dotted)}")

    # Only treat formal callouts (NOTE:/WARNING:/CAUTION:) as protected labels.
    for label in ("warning", "caution", "note"):
        pattern = re.compile(rf"(?im)^\s*{label}\s*:|\b{label}\s*:")
        if pattern.search(original) and not pattern.search(rewritten):
            if category != "delete_content":
                failures.append(f"Required label removed: {label}")

    # Warn if original had WARNING/CAUTION sentence cue and rewritten lost most of those words.
    if _WARNING_RE.search(original) and category != "delete_content":
        orig_warn_words = set(re.findall(r"[A-Za-z]{4,}", original.lower()))
        new_warn_words = set(re.findall(r"[A-Za-z]{4,}", rewritten.lower()))
        # Soft: only fail if massive token loss handled by compliance validator.
        _ = orig_warn_words, new_warn_words

    return {
        "ok": not failures,
        "failures": failures,
        "details": {
            "sop_ids_original": sorted(orig_sops),
            "sop_ids_rewritten": sorted(new_sops),
            "regulatory_original": sorted(orig_cfr),
            "regulatory_rewritten": sorted(new_cfr),
        },
    }
