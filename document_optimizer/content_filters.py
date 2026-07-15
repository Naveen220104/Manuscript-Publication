from __future__ import annotations

import re
from typing import Any


APPROVAL_METADATA_LABEL_RE = re.compile(
    r"\b(prepared by|reviewed by|approved by|name|role|date(?:\s*&\s*time)?|date and time)\b",
    re.IGNORECASE,
)
APPROVAL_METADATA_KEYWORD_RE = re.compile(
    r"\b(document approval details|approval details|reviewer details|approver details|author details|preparer details|"
    r"author/preparer details|signatory details|signature|signatures|e-signature|esignature|electronic signature)\b",
    re.IGNORECASE,
)
SOP_METADATA_RE = re.compile(
    r"\b(standard operating procedure|sop title|sop no\.?|version no\.?)\b",
    re.IGNORECASE,
)
SYSTEM_GENERATED_NOTE_RE = re.compile(
    r"this is an electronically generated document and does not require a signature\.?",
    re.IGNORECASE,
)
WORD_PLACEHOLDER_TEXT_RE = re.compile(
    r"\bgrab your reader[’']?s attention with a great quote from the document\b|"
    r"\buse this space to emphasize a key point\b|"
    r"\bto place this text box anywhere on the page\b",
    re.IGNORECASE,
)
DOCUMENT_EXPORT_METADATA_RE = re.compile(
    r"\b(exported|printed|generated)\s+by\b",
    re.IGNORECASE,
)
DOCUMENT_EXPORT_OCR_NOISE_RE = re.compile(
    r"\b(?:illipyb|yb\s*pill|pill\s*yb|ratharaju|quality/bbi|/quality/bbi)\b",
    re.IGNORECASE,
)
DOCUMENT_STATUS_STAMP_RE = re.compile(
    r"^\s*(?:release\s+)?(?:pending|approved|rejected|obsolete|superseded|effective|draft)\s*$",
    re.IGNORECASE,
)
REFERENCE_COPY_RE = re.compile(r"\bref\w{2,10}\s+copy\b", re.IGNORECASE)
CONFIDENTIAL_WORK_PRODUCT_RE = re.compile(r"\bconfidential\s+work\s+product\b", re.IGNORECASE)
DOCUMENT_CONTROL_SIDEBAR_RE = re.compile(r"^\W*(?:this\s+doc\w*|sihT)\b", re.IGNORECASE)
DOCUMENT_HEADER_FOOTER_RE = re.compile(
    r"\b(corporate|quality|facility|global|department|sub\s+department|assurance|"
    r"confidential|work\s+product|page\s+\d+\s+of\s+\d+|ref\w{2,10}\s+copy)\b",
    re.IGNORECASE,
)
DOCUMENT_HEADER_LABEL_RE = re.compile(
    r"^\s*(facility|department|sub\s+department)\b",
    re.IGNORECASE,
)
PERSON_NAME_RE = re.compile(r"\b[A-Za-z]+[._][A-Za-z]+(?:[._][A-Za-z]+)*\b")
LABEL_VALUE_RE = re.compile(r"^\s*[-*]?\s*[A-Za-z][A-Za-z0-9 /_-]{1,40}\s*[:=-]\s*\S+")
PAGE_NUMBER_ONLY_RE = re.compile(
    r"^\s*(?:page\s*)?\d+\s*(?:of|/)\s*\d+\s*$",
    re.IGNORECASE,
)
PAGE_NUMBER_LINE_RE = re.compile(
    r"^\s*page\s+\d+(?:\s+of\s+\d+)?\s*$",
    re.IGNORECASE,
)
TOC_TITLE_RE = re.compile(r"^\s*(?:table\s+of\s+contents|contents)\s*$", re.IGNORECASE)
TOC_ENTRY_RE = re.compile(
    r"^\s*(?:\d+(?:\.\d+)*\s+)?[A-Za-z][A-Za-z0-9 ,;:()/_&'-]{2,}"
    r"(?:\.{2,}|\s{3,})\s*\d+\s*$",
    re.IGNORECASE,
)
NUMBERED_TOC_ENTRY_RE = re.compile(
    r"^\s*\d+(?:\.\d+){0,4}\s+[A-Za-z][A-Za-z0-9 ,;:()/_&'-]{2,}\s+\d+\s*$",
    re.IGNORECASE,
)


def filter_entries_for_analysis(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    ignored_indexes = {
        index for index, entry in enumerate(entries)
        if is_ignored_noncontent_entry(entry)
    }
    if not ignored_indexes:
        return entries

    filtered: list[dict[str, Any]] = []
    for index, entry in enumerate(entries):
        if index in ignored_indexes:
            continue
        if entry.get("is_blank_paragraph"):
            previous_index = _nearest_nonblank_index(entries, index, -1)
            next_index = _nearest_nonblank_index(entries, index, 1)
            if previous_index in ignored_indexes or next_index in ignored_indexes:
                continue
        filtered.append(entry)
    return filtered


def filter_entries_for_optimization_scope(
    entries: list[dict[str, Any]],
    *,
    exclude_first_page: bool = True,
    exclude_toc_pages: bool = True,
) -> list[dict[str, Any]]:
    """Return only pages that should be checked by optimization rules."""
    excluded_pages: set[int] = set()
    if exclude_first_page:
        pages = _entry_pages(entries)
        if pages:
            excluded_pages.add(min(pages))
    if exclude_toc_pages:
        excluded_pages.update(detect_table_of_contents_pages(entries))
    if not excluded_pages:
        return entries
    return [
        entry
        for entry in entries
        if int(entry.get("page_number", 1) or 1) not in excluded_pages
    ]


def optimization_scope_metadata(entries: list[dict[str, Any]]) -> dict[str, Any]:
    pages = _entry_pages(entries)
    first_page = min(pages) if pages else 0
    toc_pages = sorted(detect_table_of_contents_pages(entries))
    excluded_pages = sorted({page for page in ([first_page] if first_page else []) + toc_pages})
    content_pages = sorted(page for page in pages if page not in set(excluded_pages))
    return {
        "excluded_first_page": first_page,
        "excluded_toc_pages": toc_pages,
        "excluded_pages": excluded_pages,
        "content_pages": content_pages,
        "content_page_count": len(content_pages),
    }


def detect_table_of_contents_pages(entries: list[dict[str, Any]]) -> set[int]:
    pages: dict[int, list[dict[str, Any]]] = {}
    for entry in entries:
        page_number = int(entry.get("page_number", 1) or 1)
        pages.setdefault(page_number, []).append(entry)

    toc_pages: set[int] = set()
    previous_was_toc = False
    for page_number in sorted(pages):
        page_entries = pages[page_number]
        if _page_has_toc_title(page_entries) or (previous_was_toc and _page_looks_like_toc(page_entries)):
            toc_pages.add(page_number)
            previous_was_toc = True
            continue
        previous_was_toc = False
    return toc_pages


def is_ignored_noncontent_entry(entry: dict[str, Any]) -> bool:
    text = str(entry.get("text", "") or "").strip()
    if not text:
        return False
    if SYSTEM_GENERATED_NOTE_RE.search(text):
        return True
    if WORD_PLACEHOLDER_TEXT_RE.search(text):
        return True
    if DOCUMENT_EXPORT_METADATA_RE.search(text):
        return True
    if DOCUMENT_EXPORT_OCR_NOISE_RE.search(text):
        return True
    if DOCUMENT_STATUS_STAMP_RE.match(text):
        return True
    if REFERENCE_COPY_RE.search(text) or CONFIDENTIAL_WORK_PRODUCT_RE.search(text):
        return True
    if DOCUMENT_CONTROL_SIDEBAR_RE.search(text):
        return True
    if PAGE_NUMBER_ONLY_RE.match(text) or PAGE_NUMBER_LINE_RE.match(text):
        return True

    lines = [line.strip() for line in (entry.get("lines") or text.splitlines()) if str(line).strip()]
    lower_text = text.lower()
    approval_label_hits = sum(1 for line in lines if APPROVAL_METADATA_LABEL_RE.search(line))
    approval_keyword_hits = sum(1 for line in lines if APPROVAL_METADATA_KEYWORD_RE.search(line))
    sop_hits = sum(1 for line in lines if SOP_METADATA_RE.search(line))
    person_name_hits = sum(1 for line in lines if PERSON_NAME_RE.search(line))
    structured_lines = _structured_lines(entry)
    header_footer_hits = len(DOCUMENT_HEADER_FOOTER_RE.findall(text))

    if SOP_METADATA_RE.search(lower_text):
        if len(lines) <= 4 or entry.get("is_heading") or structured_lines:
            return True
    if _is_short_document_header_footer(text, header_footer_hits):
        return True
    if header_footer_hits >= 5 and len(text.split()) <= 80:
        return True

    if approval_label_hits >= 2:
        return True
    if approval_keyword_hits >= 2 and structured_lines:
        return True
    if approval_label_hits >= 1 and approval_keyword_hits >= 1:
        return True
    if structured_lines and approval_label_hits >= 1 and person_name_hits >= 1:
        return True
    if structured_lines and sop_hits >= 1:
        return True
    return False


def _entry_pages(entries: list[dict[str, Any]]) -> list[int]:
    return sorted({int(entry.get("page_number", 1) or 1) for entry in entries})


def _is_short_document_header_footer(text: str, header_footer_hits: int) -> bool:
    words = text.split()
    if len(words) > 12:
        return False
    if DOCUMENT_HEADER_LABEL_RE.search(text) and header_footer_hits >= 2:
        return True
    return header_footer_hits >= 3 and not any(char in text for char in ".:;")


def _page_has_toc_title(entries: list[dict[str, Any]]) -> bool:
    return any(TOC_TITLE_RE.match(str(entry.get("text", "") or "").strip()) for entry in entries)


def _page_looks_like_toc(entries: list[dict[str, Any]]) -> bool:
    lines = _page_text_lines(entries)
    if not lines:
        return False
    toc_hits = sum(1 for line in lines if _line_looks_like_toc_entry(line))
    if toc_hits >= 3:
        return True
    return toc_hits >= 2 and (toc_hits / max(1, len(lines))) >= 0.45


def _line_looks_like_toc_entry(line: str) -> bool:
    stripped = str(line or "").strip()
    if not stripped or len(stripped) < 6:
        return False
    if PAGE_NUMBER_ONLY_RE.match(stripped) or PAGE_NUMBER_LINE_RE.match(stripped):
        return False
    return bool(TOC_ENTRY_RE.match(stripped) or NUMBERED_TOC_ENTRY_RE.match(stripped))


def _page_text_lines(entries: list[dict[str, Any]]) -> list[str]:
    lines: list[str] = []
    for entry in entries:
        raw_lines = entry.get("lines") or str(entry.get("text", "") or "").splitlines()
        for line in raw_lines:
            text = str(line or "").strip()
            if text:
                lines.append(text)
    return lines


def _nearest_nonblank_index(entries: list[dict[str, Any]], start_index: int, step: int) -> int | None:
    cursor = start_index + step
    while 0 <= cursor < len(entries):
        if not entries[cursor].get("is_blank_paragraph"):
            return cursor
        cursor += step
    return None


def _structured_lines(entry: dict[str, Any]) -> list[str]:
    text = str(entry.get("text", "") or "")
    lines = [line.strip() for line in (entry.get("lines") or text.splitlines()) if line.strip()]
    return [line for line in lines if LABEL_VALUE_RE.search(line)]
