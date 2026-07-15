from __future__ import annotations

import json
import math
import os
import re
import importlib
import threading
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from difflib import SequenceMatcher
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List

from content_filters import filter_entries_for_analysis
from image_detection import (
    build_side_by_side_solution,
    cropped_image_path_for_merge,
    detect_blank_workspace_solution_with_fallback,
    is_likely_flowchart_or_diagram,
)


Issue = Dict[str, Any]
ProgressCallback = Callable[[dict[str, Any]], None]

SEMANTIC_MODEL_NAME = "sentence-transformers/all-MiniLM-L6-v2"
SEMANTIC_MODEL_ENABLED = str(
    os.getenv("DOCUMENT_OPTIMIZER_ENABLE_SEMANTIC_MODEL", "false")
).strip().lower() in {"1", "true", "yes", "on"}
SEMANTIC_MODEL_ALLOW_DOWNLOAD = str(
    os.getenv("DOCUMENT_OPTIMIZER_ALLOW_MODEL_DOWNLOAD", "false")
).strip().lower() in {"1", "true", "yes", "on"}
BUILD_IMAGE_LAYOUT_SOLUTIONS = str(
    os.getenv("DOCUMENT_OPTIMIZER_BUILD_IMAGE_LAYOUT_SOLUTIONS", "false")
).strip().lower() in {"1", "true", "yes", "on"}
_SEMANTIC_MODEL = None
_SEMANTIC_MODEL_LOCK = threading.Lock()
SEMANTIC_DUPLICATE_THRESHOLD = 0.80
TFIDF_DUPLICATE_THRESHOLD = 0.85
DUPLICATE_THRESHOLD = SEMANTIC_DUPLICATE_THRESHOLD
VERBOSE_WORD_LIMIT = 25
LOW_INFORMATION_MIN_WORDS = 25
SECTION_DUPLICATION_MIN_WORDS = 12
MIN_FLAGGED_TEXT_LINES = 5
MIN_LANGUAGE_ISSUE_SOURCE_LINES = 4
MIN_VERBOSITY_EVIDENCE_LINES = 4
MIN_VERBOSITY_WORD_COUNT = 35
MIN_PASSIVE_VOICE_SOURCE_LINES = 3
MIN_SHORT_SPACING_RUN = 4
MAX_SHORT_SPACING_WORDS = 5
DOCUMENT_METADATA_LINE_RE = re.compile(
    r"\b(?:prepared\s+by|reviewed\s+by|approved\s+by|version\s+\d+(?:\.\d+)*|"
    r"confidential\s+document|confidential\s+work\s+product|internal\s+use\s+only|reference\s+copy|"
    r"exported\s+by|electronically\s+signed|date:\s*[A-Za-z]+\s+\d{1,2},?\s+\d{4})\b",
    re.IGNORECASE,
)
DOCUMENT_STATUS_STAMP_RE = re.compile(
    r"^\s*(?:release\s+)?(?:pending|approved|rejected|obsolete|superseded|effective|draft)\s*$",
    re.IGNORECASE,
)
NUMBERED_SECTION_TITLE_RE = re.compile(
    r"^\s*\d+(?:\.\d+){0,3}\s+[A-Z][A-Z0-9 /(),&-]{3,}\s*$"
)
TABLE_CELL_PROMPT_RE = re.compile(
    r"^\s*(?:determine|provide|specify|record|document|enter|select|verify|initiate|assign|perform|create|approve|"
    r"complete|notify|included\s+requirement)\b.*:?\s*$",
    re.IGNORECASE,
)
REVISION_HISTORY_LAYOUT_RE = re.compile(
    r"\b(?:revision\s+history|version\s+number|effective\s+date|change\s+control\s+number|summary\s+of\s+changes|"
    r"included\s+requirement|retention\s+of\s+records|release\s+pending|facility\s+global\s+department|"
    r"corporate\s+quality\s+assurance|sub\s+department|gop\s+revised|revised\s+to\s+include|"
    r"approve\s+\d+(?:st|nd|rd|th)?\s+extension\s+request|complete\s+qa\s+review|notify\s+health\s+authorit)\b",
    re.IGNORECASE,
)
AFFILIATION_STATEMENT_RE = re.compile(
    r"\b(?:biocon\s+biologics|affiliates?)\b",
    re.IGNORECASE,
)
MIN_VERTICAL_GAP_POINTS = 25.0
MIN_PDF_BOTTOM_SPACE_POINTS = 220.0
DEFAULT_SECTION_SPACING_POINTS = 25.0
DEFAULT_LINE_SPACING_POINTS = 16.0
MEDIUM_VERBOSE_WORD_LIMIT = 30
HIGH_VERBOSE_WORD_LIMIT = 40
MERGEABLE_POINT_MIN_WORDS = 4
MERGEABLE_POINT_MAX_WORDS = 20
MERGEABLE_POINT_THRESHOLD = 0.74
LOW_INFORMATION_FILLER_PHRASES = (
    "it is important to note",
    "in a way that",
    "for the purpose of",
    "really",
    "very",
)
LANGUAGE_FILLER_PHRASES = (
    "in order to",
    "due to the fact that",
    "for the purpose of",
    "it is necessary to",
    "make sure that",
    "at this point in time",
    "completely and fully",
    "each and every",
    "check and verify",
    "proper and appropriate",
    "it shall be ensured that",
    "it is important to note that",
    "basically",
    "actually",
    "really",
    "very",
)
VAGUE_LANGUAGE_PHRASES = (
    "as needed",
    "as appropriate",
    "when required",
    "where applicable",
    "in some cases",
    "various",
    "certain",
)
REDUNDANT_LANGUAGE_PHRASES = (
    "completely and fully",
    "each and every",
    "check and verify",
    "proper and appropriate",
    "final outcome result",
)
CONCISE_REPLACEMENTS = {
    "in order to": "to",
    "due to the fact that": "because",
    "for the purpose of": "to",
    "it is necessary to": "must",
    "make sure that": "ensure",
    "at this point in time": "now",
    "completely and fully": "fully",
    "each and every": "each",
    "check and verify": "verify",
    "proper and appropriate": "appropriate",
    "it shall be ensured that": "ensure that",
    "it is important to note that": "",
}
SIMPLE_CONCEPT_RE = re.compile(
    r"\b(login|authentication|password|username|api|system|record|form|checklist|button|screen|user)\b",
    re.IGNORECASE,
)
DEFINITION_RE = re.compile(
    r"^\s*(?P<term>[A-Za-z][A-Za-z0-9 /_-]{1,60})\s+(?:is|refers to|means|shall mean)\s+(?P<definition>.+)$",
    re.IGNORECASE,
)
SENTENCE_RE = re.compile(r"[^.!?]+[.!?]?")
LABEL_VALUE_RE = re.compile(r"^\s*[-*]?\s*[A-Za-z][A-Za-z0-9 /_-]{1,40}\s*[:=-]\s*\S+")
PASSIVE_RE = re.compile(
    r"\b(am|are|is|was|were|be|been|being|shall be|will be|should be|must be)\s+"
    r"(?:\w+ly\s+)?(\w+(?:ed|en)|built|done|made|given|known|shown|seen|kept|sent|set|put|held|written|ensured)\b",
    re.IGNORECASE,
)
IMAGE_PLACEHOLDER_RE = re.compile(
    r"^\s*(?:"
    r"\[?\s*(?:image|img|picture|photo|graphic|diagram|illustration|figure|fig\.?|icon|symbol|screenshot|button image|ui button image|visual object)\s*[^\]]*\]?"
    r"|(?:image|img|picture|photo|graphic|diagram|illustration|figure|fig\.?|icon|symbol|screenshot|button image|ui button image|visual object)\s*\d*\s*:?.*"
    r")\s*$",
    re.IGNORECASE,
)
SHORT_BULLET_RE = re.compile(r"^\s*(?:[•\-*]|\d+[\.)])\s+")
LETTERED_POINT_RE = re.compile(r"^\s*(?:\d+(?:\.\d+){1,5}\.?\s*)?([a-z])[\.)]\s+", re.IGNORECASE)
ROMAN_POINT_RE = re.compile(r"^\s*(?:[ivx]+)[\.)]\s+", re.IGNORECASE)
PROCEDURAL_POINT_RE = re.compile(r"^\s*\d+(?:\.\d+){1,5}\.?\s+")
MERGE_CONTENT_BULLET_WORD_LIMIT = 14
MERGE_CONTENT_LETTERED_WORD_LIMIT = 28
MERGE_CONTENT_MIN_LETTERED_RUN = 3
MERGE_CONTENT_PROCEDURE_WORD_LIMIT = 28
MERGE_CONTENT_MIN_BULLET_RUN = 5
MERGE_CONTENT_MIN_PROCEDURE_RUN = 2
MERGE_CONTENT_ACTION_WORD_LIMIT = 24
MERGE_CONTENT_MIN_ACTION_RUN = 3
INLINE_LETTERED_POINT_WORD_LIMIT = 34
SUPPORTING_ONLY_RE = re.compile(
    r"\b(example|examples|sample|samples|form|forms|template|templates|reference|references|"
    r"reference table|supporting detail|supporting details)\b",
    re.IGNORECASE,
)
ANNEX_RE = re.compile(r"\b(annex|annexure|appendix|attachment)\b", re.IGNORECASE)
ISSUE_CATALOG = {
    "semantic_redundancy": {
        "category_title": "Semantic redundancy",
        "category_description": "Same idea expressed multiple times with slight wording changes",
        "reference_example": '"The system ensures security" vs "Security is maintained by the system at all times"',
        "techniques": ["SBERT embeddings", "Cosine similarity", "Section-context rewrite"],
        "llm_assisted": True,
        "detection_steps": [
            "Generate sentence/paragraph embeddings (SBERT).",
            "Compute cosine similarity matrix across all segments.",
            "Cluster pairs with similarity above 0.85.",
            "LLM confirms mergeability: Do these convey identical intent?",
        ],
    },
    "low_information_density": {
        "category_title": "Low information density",
        "category_description": "High word count with low unique informational value",
        "reference_example": "150-word paragraph explaining a simple login step",
        "techniques": ["TF-IDF scoring", "Token entropy", "Unique token ratio", "Compression rewrite"],
        "llm_assisted": True,
        "detection_steps": [
            "Compute TF-IDF scores per paragraph.",
            "Measure entropy and unique token ratio.",
            "Flag low-density paragraphs.",
            "LLM rewrite: Compress without losing meaning in 40% fewer words.",
        ],
    },
    "verbosity_wordiness": {
        "category_title": "Verbosity / wordiness",
        "category_description": "Unnecessarily long sentence constructions",
        "reference_example": '"It is important to note that..." is removable filler',
        "techniques": ["Sentence length threshold", "Filler phrase detection", "Concise rewrite"],
        "llm_assisted": True,
        "detection_steps": [
            "Flag sentences longer than 25 words.",
            "Detect filler phrases via rule-based list.",
            "LLM compression retaining all entities and actions.",
        ],
    },
    "structural_misfit": {
        "category_title": "Structural misfit",
        "category_description": "Dense prose that should be a table or list",
        "reference_example": "Paragraph describing 5 API fields instead of a table",
        "techniques": ["Label-value pattern detection", "Enumeration detection", "Structure conversion rewrite"],
        "llm_assisted": True,
        "detection_steps": [
            "Detect enumerations via regex (first, second, etc.).",
            "LLM classifies whether paragraph should become table or list.",
            "Auto-transform using schema extraction.",
        ],
    },
    "table_padding": {
        "category_title": "Table padding",
        "category_description": "Table cells or gutters use more internal space than needed, which wastes page area",
        "reference_example": "A table with comfortable cell margins and wide internal gutters that could be tightened",
        "techniques": ["OOXML table margin scan", "PDF table gutter analysis", "Layout compaction guidance"],
        "llm_assisted": False,
        "detection_steps": [
            "Inspect table cell margins or PDF table gutters.",
            "Flag tables whose cell padding or internal spacing is generous enough to waste page space.",
            "Recommend tightening the table layout without removing content.",
        ],
    },
    "section_level_duplication": {
        "category_title": "Section-level duplication",
        "category_description": "Entire sections overlapping in intent",
        "reference_example": '"Security Overview" and "Data Protection Approach" repeating same content',
        "techniques": ["Section embeddings", "Hierarchical overlap comparison", "Consolidation rewrite"],
        "llm_assisted": True,
        "detection_steps": [
            "Generate section-level embeddings.",
            "Hierarchical clustering of sections.",
            "LLM summarizes each section.",
            "Compare summaries for overlap.",
        ],
    },
    "merge_content": {
        "category_title": "Merge content",
        "category_description": "Short fragmented points inside the same section that can be merged into one or two concise points",
        "reference_example": "Several short procedure lines in the same section that can become one concise instruction",
        "techniques": ["combine_bullets", "combine_fragmented_points"],
        "llm_assisted": False,
        "detection_steps": [
            "Detect runs of 5 or more short bullet, numbered, or procedure lines.",
            "Require each detected point to be 14 words or fewer after removing the marker.",
            "Keep each run within one section context and never merge across section headings.",
            "Recommend one clear single point, or at most two concise points, with fewer total words.",
        ],
    },
    "over_explanation": {
        "category_title": "Verbosity / wordiness",
        "category_description": "Simple concepts explained with more detail than needed",
        "reference_example": "2 pages explaining a simple concept that could be stated much more briefly",
        "techniques": ["Concept complexity classification", "Explanation length benchmark", "Disproportion check"],
        "llm_assisted": True,
        "detection_steps": [
            "Identify concept complexity via LLM (basic vs advanced).",
            "Compare explanation length to benchmark.",
            "LLM: Is this explanation disproportionate to concept complexity?",
        ],
    },
    "irrelevant_content": {
        "category_title": "Irrelevant content",
        "category_description": "Content not aligned to the document goal",
        "reference_example": "Detailed history of technology in a system design doc",
        "techniques": ["Objective embedding", "Section-to-objective similarity", "Low-similarity validation"],
        "llm_assisted": True,
        "detection_steps": [
            "Define document objective vector via embedding.",
            "Compute similarity of each section to the objective.",
            "Flag low-similarity sections and validate with LLM.",
        ],
    },
    "repeated_definitions": {
        "category_title": "Repeated definitions",
        "category_description": "Same term defined multiple times across doc",
        "reference_example": '"API is..." repeated in 3 sections',
        "techniques": ["Entity extraction", "Definition pattern mapping", "Definition consolidation"],
        "llm_assisted": True,
        "detection_steps": [
            "Extract entities and definition patterns.",
            "Map term-definition pairs across document.",
            "Flag duplicate definitions and suggest consolidation.",
        ],
    },
    "flow_breaks": {
        "category_title": "Flow breaks / logical discontinuity",
        "category_description": "Poor sequencing causing repetition elsewhere",
        "reference_example": "Jump from architecture to UI and back to architecture",
        "techniques": ["Coherence scoring", "Topic-jump distance", "Logical reorder suggestion"],
        "llm_assisted": True,
        "detection_steps": [
            "LLM coherence scoring between adjacent sections.",
            "Detect topic jumps via embedding distance.",
            "Suggest reordering based on logical flow.",
        ],
    },
    "passive_voice_overuse": {
        "category_title": "Passive voice overuse",
        "category_description": "Indirect constructions inflating sentence length",
        "reference_example": '"Data is processed by the system"',
        "techniques": ["POS tagging", "Dependency parsing", "Active-voice rewrite"],
        "llm_assisted": True,
        "detection_steps": [
            "POS tagging and dependency parsing.",
            "Detect passive voice structures (is/was + past participle).",
            "Rewrite with LLM using active voice constraint.",
        ],
    },
    "formatting_inefficiency": {
        "category_title": "Line spacing / blank space reduction",
        "category_description": "Extra line spacing, blank space, or manual breaks that waste page space",
        "reference_example": "Single-line paragraphs separated by extra blank space or manual page breaks",
        "techniques": ["Paragraph run analysis", "Manual break detection", "Layout compaction guidance"],
        "llm_assisted": False,
        "detection_steps": [
            "Scan for manual page breaks and isolated short paragraphs.",
            "Detect spacing-heavy runs that consume page space without adding content.",
            "Flag layout patterns that can be tightened without changing meaning.",
        ],
    },
    "image_detection": {
        "category_title": "Image optimization",
        "category_description": "Screenshots may contain removable blank workspace, or related screenshots can be placed side by side",
        "reference_example": "A screenshot with removable blank workspace, or related screenshots that can share a row",
        "techniques": ["Image Crop", "Side by Side Images"],
        "llm_assisted": False,
        "detection_steps": [
            "Image Crop: Screenshots contain removable blank right-side or bottom-side workspace.",
            "Side by Side Images: Related screenshots are stacked vertically but can be placed side by side.",
            "Generate visual solution previews such as cropped screenshots or side-by-side composites.",
            "Flag only the image changes that preserve readability and instruction intent.",
        ],
    },
}

ISSUE_SEVERITY = {
    "semantic_redundancy": "Very High",
    "low_information_density": "Very High",
    "verbosity_wordiness": "Very High",
    "structural_misfit": "High",
    "table_padding": "High",
    "section_level_duplication": "High",
    "merge_content": "Very High",
    "over_explanation": "Very High",
    "irrelevant_content": "High",
    "repeated_definitions": "High",
    "flow_breaks": "Medium-High",
    "passive_voice_overuse": "Medium-High",
    "formatting_inefficiency": "High",
    "image_detection": "High",
}

SEVERITY_RANK = {
    "Very High": 0,
    "High": 1,
    "Medium-High": 2,
    "Medium": 3,
    "Medium-Low": 4,
    "Low": 5,
}


def _project_settings() -> dict[str, Any]:
    settings_path = Path(__file__).with_name("project_settings.json")
    try:
        data = json.loads(settings_path.read_text(encoding="utf-8"))
    except Exception:
        data = {}
    spaces = data.get("spaces") if isinstance(data.get("spaces"), dict) else {}
    return {
        "section_spacing": max(1.0, _float_setting(spaces.get("section_spacing"), DEFAULT_SECTION_SPACING_POINTS)),
        "line_spacing": max(0.0, _float_setting(spaces.get("line_spacing"), DEFAULT_LINE_SPACING_POINTS)),
        "ignore_lines_startswith": [
            str(item)
            for item in (data.get("ignore_lines_startswith") or [])
            if str(item).strip()
        ],
    }


def _float_setting(value: Any, default: float) -> float:
    try:
        return float(value)
    except Exception:
        return float(default)


def analyze_text(located_text: Iterable[dict], progress_callback: ProgressCallback | None = None) -> List[Issue]:
    source_entries = [
        entry
        for entry in located_text
        if str(entry.get("text", "")).strip() or entry.get("has_manual_page_break") or entry.get("is_blank_paragraph")
    ]
    entries = filter_entries_for_analysis(source_entries)
    issues: List[Issue] = []

    independent_detectors = [
        _find_low_information_density,
        _find_verbose_sentences,
        _find_over_explanation,
        _find_repeated_definitions,
        _find_merge_content_issues,
        _find_flow_breaks,
        _find_passive_voice_overuse,
        lambda current_entries: _find_formatting_issues(current_entries, progress_callback=progress_callback),
    ]
    with ThreadPoolExecutor(max_workers=len(independent_detectors)) as executor:
        for detector_issues in executor.map(lambda detector: detector(entries), independent_detectors):
            issues.extend(detector_issues)

    if progress_callback:
        progress_callback({
            "phase": "text_similarity_analysis",
            "message": "Checking repeated wording and section overlap",
        })

    if progress_callback:
        progress_callback({
            "phase": "text_analysis_complete",
            "message": "Document text analysis complete",
        })

    exclusive_structural_keys = {
        _issue_location_key(issue)
        for issue in issues
        if issue.get("issue_type") == "structural_misfit"
    }
    if exclusive_structural_keys:
        issues = [
            issue
            for issue in issues
            if issue.get("issue_type") == "structural_misfit" or _issue_location_key(issue) not in exclusive_structural_keys
        ]

    issues = [
        issue for issue in issues
        if _issue_meets_minimum_length(issue)
    ]
    issues = _remove_duplicate_detection_issues(issues)
    issues = _deduplicate_repeated_analysis_issues(issues)
    issues = _prune_low_value_detection_issues(issues)
    issues = _deduplicate_overlapping_language_issues(issues)

    # Final validation: Ensure all verbosity and over_explanation issues have "Very High" severity
    for issue in issues:
        if issue.get("issue_type") in {"verbosity_wordiness", "over_explanation"}:
            issue["severity"] = "Very High"

    return sorted(
        issues,
        key=lambda issue: (
            SEVERITY_RANK.get(str(issue.get("severity", "")), 99),
            int(issue.get("page_number", 0) or 0),
            int(issue.get("line_number", 0) or 0),
            int(issue.get("paragraph_number", 0) or 0),
            str(issue.get("issue_type", "")),
        ),
    )


def _issue_targets_protected_page(issue: Issue, protected_pages: set[int]) -> bool:
    if not protected_pages:
        return False
    return int(issue.get("page_number", 0) or 0) in protected_pages


def _remove_duplicate_detection_issues(issues: list[Issue]) -> list[Issue]:
    duplicate_issue_types = {"semantic_redundancy", "section_level_duplication", "repeated_definitions"}
    return [
        issue
        for issue in issues
        if str(issue.get("issue_type", "") or "") not in duplicate_issue_types
        and not issue.get("duplicate_of")
    ]


def _deduplicate_repeated_analysis_issues(issues: list[Issue]) -> list[Issue]:
    selected: dict[tuple[Any, ...], Issue] = {}
    ordered_keys: list[tuple[Any, ...]] = []
    for issue in issues:
        key = _analysis_issue_dedupe_key(issue)
        existing = selected.get(key)
        if existing is None:
            selected[key] = issue
            ordered_keys.append(key)
            continue
        if _issue_preferred_over(issue, existing):
            selected[key] = issue
    return [selected[key] for key in ordered_keys]


def _prune_low_value_detection_issues(issues: list[Issue]) -> list[Issue]:
    language_locations = {
        _issue_location_key(issue)
        for issue in issues
        if issue.get("issue_type") in {"verbosity_wordiness", "over_explanation", "low_information_density"}
    }
    max_page = max((int(issue.get("page_number", 0) or 0) for issue in issues), default=0)

    pruned: list[Issue] = []
    for issue in issues:
        issue_type = str(issue.get("issue_type", "") or "")
        if issue_type == "verbosity_wordiness" and _is_low_value_verbosity_issue(issue):
            continue
        if issue_type == "passive_voice_overuse" and _is_low_value_passive_issue(issue, language_locations):
            continue
        if issue_type == "formatting_inefficiency" and _is_low_value_spacing_issue(issue, max_page):
            continue
        if issue_type == "merge_content" and _is_low_value_merge_content_issue(issue):
            continue
        pruned.append(issue)
    return pruned


def _deduplicate_overlapping_language_issues(issues: list[Issue]) -> list[Issue]:
    selected: list[Issue] = []
    for issue in issues:
        if str(issue.get("issue_type", "") or "") not in {
            "verbosity_wordiness",
            "over_explanation",
            "low_information_density",
            "passive_voice_overuse",
        }:
            selected.append(issue)
            continue

        replacement_index: int | None = None
        should_skip = False
        for index, existing in enumerate(selected):
            if not _language_issues_overlap(issue, existing):
                continue
            if _language_issue_priority(issue) > _language_issue_priority(existing):
                replacement_index = index
            else:
                should_skip = True
            break

        if replacement_index is not None:
            selected[replacement_index] = issue
        elif not should_skip:
            selected.append(issue)
    return selected


def _language_issues_overlap(left: Issue, right: Issue) -> bool:
    if str(right.get("issue_type", "") or "") not in {
        "verbosity_wordiness",
        "over_explanation",
        "low_information_density",
        "passive_voice_overuse",
    }:
        return False
    if _issue_location_key(left) != _issue_location_key(right):
        return False
    left_text = _language_overlap_text(left)
    right_text = _language_overlap_text(right)
    if not left_text or not right_text:
        return True
    if (
        str(left.get("verbose_source_kind", "") or "") == "single_lettered_or_numbered_point"
        and str(right.get("verbose_source_kind", "") or "") == "single_lettered_or_numbered_point"
        and left_text != right_text
    ):
        return False
    if left_text in right_text or right_text in left_text:
        return True
    return _token_overlap_ratio(left_text, right_text) >= 0.42


def _language_issue_priority(issue: Issue) -> tuple[int, int]:
    issue_type = str(issue.get("issue_type", "") or "")
    type_priority = {
        "over_explanation": 4,
        "verbosity_wordiness": 3,
        "low_information_density": 2,
        "passive_voice_overuse": 1,
    }.get(issue_type, 0)
    source_kind = str(issue.get("verbose_source_kind", "") or "")
    source_bonus = 2 if source_kind == "split_definition_row" else 1 if source_kind in {"single_lettered_or_numbered_point", "single_definition_point"} else 0
    return (type_priority, int(issue.get("optimization_score", 0) or 0) + source_bonus)


def _language_overlap_text(issue: Issue) -> str:
    text = " ".join(
        str(issue.get(key, "") or "")
        for key in ("original_text", "evidence_text", "passive_sentence", "verbose_sentence")
    )
    cleaned = _strip_pdf_ocr_noise(text).lower()
    cleaned = re.sub(r"[^a-z0-9 ]+", " ", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()[:500]


def _is_low_value_verbosity_issue(issue: Issue) -> bool:
    text = str(issue.get("original_text", "") or issue.get("evidence_text", "") or "")
    if _is_reference_or_metadata_language_noise(text):
        return True
    score = int(issue.get("optimization_score", 0) or 0)
    word_count = int(issue.get("word_count", 0) or 0)
    if score >= 32:
        return False
    if _is_definition_like_verbosity_text(text) and word_count >= 30:
        return False
    return word_count < 55


def _is_low_value_passive_issue(issue: Issue, language_locations: set[tuple[int, int]]) -> bool:
    text = str(issue.get("original_text", "") or issue.get("passive_sentence", "") or "")
    if _is_reference_or_metadata_language_noise(text):
        return True
    if re.search(r"\bretention of records\b", text, re.IGNORECASE):
        return True
    word_count = int(issue.get("word_count", 0) or 0)
    if _has_strong_passive_rewrite_signal(text):
        return False
    if word_count >= 28 and _issue_location_key(issue) in language_locations:
        return False
    return True


def _is_low_value_spacing_issue(issue: Issue, max_page: int) -> bool:
    if str(issue.get("spacing_issue_kind", "") or "") == "section_block_gap":
        anchor_text = (
            str(issue.get("original_text", "") or "").strip()
            or str(issue.get("evidence_text", "") or "").strip()
        )
        return not _section_gap_anchor_is_substantive(anchor_text)
    if str(issue.get("spacing_issue_kind", "") or "") != "bottom_page_space":
        return False
    page_number = int(issue.get("page_number", 0) or 0)
    if max_page and page_number >= max_page - 1:
        return False
    evidence_text = " ".join(
        str(issue.get(key, "") or "")
        for key in ("original_text", "evidence_text", "next_context")
    )
    return not _section_gap_anchor_is_substantive(evidence_text)


def _section_gap_anchor_is_substantive(text: str) -> bool:
    normalized = re.sub(r"\s+", " ", str(text or "").strip())
    if not normalized:
        return False
    normalized = re.sub(r"\bsentence:\s*", "", normalized, flags=re.IGNORECASE)
    normalized = re.sub(r"\b(?:image|table):\s*", "", normalized, flags=re.IGNORECASE)
    normalized = re.sub(r"\s*\[gap:[^\]]+\]\s*", " ", normalized, flags=re.IGNORECASE).strip()
    normalized = re.sub(r"^\s*\d+(?:\.\d+)*\.?\s*", "", normalized).strip()
    if not normalized:
        return False
    words = re.findall(r"\b[A-Za-z]+\b", normalized)
    unique_words = {word.lower() for word in words}
    has_reference_code = bool(re.search(r"\b[A-Z]{2,}(?:-[A-Z0-9]{2,}){2,}\b", normalized))
    if has_reference_code:
        return True
    if len(words) <= 2:
        return False
    if len(words) <= 4 and len(unique_words) <= 2:
        return False
    if normalized.rstrip().endswith(":") and len(words) <= 6:
        return False
    return len(words) >= 8


def _is_low_value_merge_content_issue(issue: Issue) -> bool:
    text = str(issue.get("original_text", "") or issue.get("evidence_text", "") or "")
    lower = re.sub(r"\s+", " ", text.lower())
    if re.search(r"\b(?:probable root|hypothesis testing conducted|incorrect instrument parameters|equipment failure|analytical error|sampling error)\b", lower):
        return True
    if re.search(r"\b(?:description|function|due date|owner|attachments?|batch is restricted|client notification|amendment summary|updated procedure|revised definitions)\b", lower):
        return False
    return False


def _text_contains_numbered_outline_marker(text: str) -> bool:
    normalized = re.sub(r"\s+", " ", str(text or "").strip())
    if not normalized:
        return False
    if _numbered_outline_marker(normalized):
        return True
    return bool(re.search(r"\b\d+(?:\.\d+){0,5}\.?\s+[A-Z][A-Z0-9 /&()_-]{2,}", normalized))


def _is_reference_or_metadata_language_noise(text: str) -> bool:
    stripped = re.sub(r"\s+", " ", str(text or "").strip())
    if not stripped:
        return True
    lower = stripped.lower()
    if _is_document_metadata_text(stripped):
        return True
    if re.search(r"\b(?:eudralex|ich q\d|21\s*cfr|eu guidelines|annexure?|attachment)\b", lower):
        return True
    if re.match(r"^\s*\d+(?:\.\d+)*\s+retention of records\b", lower):
        return False
    if re.match(r"^\s*\d+(?:\.\d+)*\s+(?:references?|annexure?|attachments?)\b", lower):
        return True
    return False


def _is_definition_like_verbosity_text(text: str) -> bool:
    lower = re.sub(r"\s+", " ", str(text or "").lower())
    return bool(
        re.search(
            r"\b(?:refers to|process used to determine|impact refers to|is a structured|"
            r"calendar day|business day|impact assessment|validated state of equipment)\b",
            lower,
        )
    )


def _table_like_entry_has_verbose_prose(entry: dict[str, Any], text: str, source_line_count: int) -> bool:
    if not _meets_verbosity_line_requirement(source_line_count, text):
        return False
    words = re.findall(r"\b\w+\b", str(text or ""))
    if len(words) < MEDIUM_VERBOSE_WORD_LIMIT:
        return False
    return _is_definition_or_instruction_verbosity_text(text)


def _is_definition_or_instruction_verbosity_text(text: str) -> bool:
    normalized = re.sub(r"\s+", " ", str(text or "").strip())
    if not normalized:
        return False
    lower = normalized.lower()
    if _is_definition_like_verbosity_text(normalized):
        return True
    if re.search(
        r"\b(?:is a|is an|refers to|means|shall mean|its purpose is|performed by|"
        r"conducted to|used to|assigned during|responsible employee|must promptly|"
        r"must immediately|must independently|hold the results|initiate an|"
        r"compare this|not used to generate|in order to|for the purpose of)\b",
        lower,
    ):
        return True
    if re.match(r"^\s*(?:[a-z]|[ivxlcdm]+)\.\s+[A-Z][A-Za-z /()-]{2,50}\s+(?:A|An|The)\s+", normalized):
        return True
    if re.match(r"^\s*(?:[a-z]|[ivxlcdm]+)\.\s+", normalized, re.IGNORECASE) and re.search(
        r"\b(?:must|shall|perform|document|notify|identify|initiate|compare|hold|assess|refer)\b",
        lower,
    ):
        return True
    return False


def _has_strong_passive_rewrite_signal(text: str) -> bool:
    lower = _strip_pdf_ocr_noise(str(text or "").lower())
    lower = re.sub(r"\s+", " ", lower)
    return bool(
        re.search(
            r"\b(?:result is identified|results? (?:is|are) identified|must not be discarded|must not be destroyed|"
            r"has been fully completed|must be performed by|no assignable root cause is identified|"
            r"retesting is justified and approved|has been determined that a detailed investigation|"
            r"record is to be closed|are not compromised|immediate actions are required|shall be considered|"
            r"shall be performed|is assessed|it'?s assessed|support is required|inputs are required|"
            r"information is verified|is required to be notified|shall be notified)\b",
            lower,
        )
    )


def _strip_pdf_ocr_noise(text: str) -> str:
    return re.sub(
        r"\b(?:etad|tropxe|lbb|ytilauq|ujarantar|dengis|yllacinortcele|neeb|sah|tnemucod)\b",
        " ",
        str(text or ""),
        flags=re.IGNORECASE,
    )


def _clean_display_ocr_noise(text: str) -> str:
    cleaned = _strip_pdf_ocr_noise(text)
    cleaned = re.sub(r"\(\s*\)", " ", cleaned)
    cleaned = re.sub(r"\[\s*\]", " ", cleaned)
    cleaned = re.sub(r"\s*/\s*(?:/+\s*)+", " / ", cleaned)
    cleaned = re.sub(r"(?:\s*/\s*){2,}", " / ", cleaned)
    cleaned = re.sub(r"\s+([,.;:])", r"\1", cleaned)
    cleaned = re.sub(r"\(\s+", "(", cleaned)
    cleaned = re.sub(r"\s+\)", ")", cleaned)
    cleaned = re.sub(r"\s{2,}", " ", cleaned)
    return cleaned.strip()


def _analysis_issue_dedupe_key(issue: Issue) -> tuple[Any, ...]:
    issue_type = str(issue.get("issue_type", "") or "")
    page_number = int(issue.get("page_number", 0) or 0)
    paragraph_number = int(issue.get("paragraph_number", 0) or 0)
    normalized_text = _dedupe_text(str(issue.get("original_text", "") or issue.get("evidence_text", "") or ""))
    if issue_type in {"verbosity_wordiness", "over_explanation", "low_information_density", "passive_voice_overuse"}:
        return ("language", page_number, paragraph_number, normalized_text)
    if issue_type == "formatting_inefficiency":
        spacing_kind = str(issue.get("spacing_issue_kind", "") or issue.get("issue_name", "") or "")
        return ("formatting", spacing_kind, page_number, paragraph_number, normalized_text)
    if issue_type == "image_detection":
        image_kind = str(issue.get("image_issue_kind", "") or "")
        image_paths = tuple(
            str(image.get("path", "") or "")
            for image in (issue.get("source_evidence_images") or issue.get("evidence_images") or [])
            if isinstance(image, dict)
        )
        return ("image", image_kind, image_paths or (page_number, paragraph_number))
    return (issue_type, page_number, paragraph_number, normalized_text)


def _dedupe_text(text: str) -> str:
    normalized = re.sub(r"\s+", " ", str(text or "").strip().lower())
    normalized = re.sub(r"[^a-z0-9 ]+", "", normalized)
    return normalized[:220]


def _issue_preferred_over(candidate: Issue, existing: Issue) -> bool:
    candidate_score = int(candidate.get("optimization_score", 0) or 0) + _analysis_issue_preference_bonus(candidate)
    existing_score = int(existing.get("optimization_score", 0) or 0) + _analysis_issue_preference_bonus(existing)
    if candidate_score != existing_score:
        return candidate_score > existing_score
    candidate_lines = int(candidate.get("source_line_count", 0) or 0)
    existing_lines = int(existing.get("source_line_count", 0) or 0)
    return candidate_lines > existing_lines


def _analysis_issue_preference_bonus(issue: Issue) -> int:
    source_kind = str(issue.get("verbose_source_kind", "") or "")
    if source_kind == "split_definition_row":
        return 3
    if source_kind in {"single_lettered_or_numbered_point", "single_definition_point"}:
        return 2
    if source_kind == "definition_or_instruction_row":
        return 1
    return 0


def _base_issue(entry: dict, issue_type: str, original_text: str, action: str, **extra: Any) -> Issue:
    citation = _locate_issue_citation(entry, original_text)
    issue = {
        "page_number": int(entry.get("page_number", 1) or 1),
        "line_number": citation["line_number"],
        "line_end_number": citation["line_end_number"],
        "paragraph_number": int(entry.get("paragraph_number", 1) or 1),
        "source_line_count": max(1, int(entry.get("line_count", 1) or 1)),
        "original_text": original_text,
        "issue_type": issue_type,
        "recommended_action": action,
        "citation": _format_issue_citation(
            int(entry.get("page_number", 1) or 1),
            citation["line_number"],
            citation["line_end_number"],
            int(entry.get("paragraph_number", 1) or 1),
        ),
    }
    issue.update(extra)
    return _enrich_issue(issue)


def _enrich_issue(issue: Issue) -> Issue:
    meta = ISSUE_CATALOG.get(str(issue.get("issue_type", "")), {})
    issue_type = str(issue.get("issue_type", "") or "")
    issue["category_title"] = meta.get("category_title", "Document Optimization")
    issue["category_description"] = meta.get("category_description", "")
    issue["reference_example"] = meta.get("reference_example", "")
    issue["techniques"] = list(meta.get("techniques", []))
    issue["llm_assisted"] = bool(meta.get("llm_assisted", False))
    
    # Always enforce Very High severity for verbosity and related issues
    if issue_type in {"verbosity_wordiness", "over_explanation"}:
        issue["severity"] = "Very High"
    else:
        issue["severity"] = str(issue.get("severity") or ISSUE_SEVERITY.get(issue_type, "Medium"))
    
    issue["issue_name"] = str(issue.get("issue_name") or meta.get("category_title", "Document optimization issue"))
    if issue_type == "formatting_inefficiency":
        _apply_spacing_subtype_metadata(issue)
    for text_key in ("original_text", "evidence_text", "passive_sentence", "verbose_sentence"):
        if issue.get(text_key):
            issue[text_key] = _clean_display_ocr_noise(str(issue.get(text_key, "") or ""))
    if issue_type == "merge_content":
        for text_key in ("original_text", "evidence_text"):
            if issue.get(text_key):
                issue[text_key] = _trim_mixed_point_section_heading(str(issue.get(text_key, "") or ""))
    duplicate = issue.get("duplicate_of")
    if isinstance(duplicate, dict) and duplicate.get("text"):
        duplicate["text"] = _clean_display_ocr_noise(str(duplicate.get("text", "") or ""))
    issue["evidence_text"] = str(issue.get("evidence_text") or issue.get("original_text", ""))
    issue["recommendation"] = str(issue.get("recommendation") or issue.get("recommended_action", ""))
    issue["suggested_text"] = str(issue.get("suggested_text") or "")
    issue["optimization_score"] = int(issue.get("optimization_score") or _optimization_score_for_issue(issue))
    issue["detection_steps"] = _build_detection_steps(issue)
    issue["intent_preservation_note"] = (
        "Apply the recommendation only by removing redundant wording, excess structure, or layout waste while keeping the original instruction, responsibility, and compliance intent unchanged."
    )
    issue["full_justification"] = _build_justification(issue)
    return issue


def _trim_mixed_point_section_heading(text: str) -> str:
    normalized = str(text or "").strip()
    if not normalized:
        return ""
    has_roman_points = bool(re.search(r"(?:(?<=^)|(?<=\s))(?:i|ii|iii|iv|v|vi|vii|viii|ix|x)\.\s+", normalized))
    has_lettered_points = bool(re.search(r"(?:(?<=^)|(?<=\s))[a-z]\.\s+(?=[A-Z])", normalized))
    if not (has_roman_points or has_lettered_points):
        return normalized
    section_match = re.search(r"(?:(?<=^)|(?<=\s))\d+(?:\.\d+){1,5}\.?\s+[A-Z]", normalized)
    if not section_match:
        return normalized
    prefix = normalized[: section_match.start()].strip(" ;\n\t")
    return prefix or normalized


def _apply_spacing_subtype_metadata(issue: Issue) -> None:
    kind = str(issue.get("spacing_issue_kind", "") or "")
    if kind == "section_block_gap":
        issue["spacing_subtype"] = "section_gap"
        issue["spacing_subtype_label"] = "Section gap"
        issue["spacing_priority"] = 0
        issue["category_description"] = "Large gap between adjacent sections or section body and the next heading"
        issue["techniques"] = ["PDF line geometry", "Numbered section transition", "Adjacent block gap"]
        issue["issue_name"] = "Section gap between document blocks"
        return
    if kind == "bottom_page_space":
        issue["spacing_subtype"] = "bottom_page_space"
        issue["spacing_subtype_label"] = "Bottom page space"
        issue["spacing_priority"] = 2
        issue["category_description"] = "Unused vertical space near the bottom of a page"
        issue["techniques"] = ["PDF page geometry", "Footer boundary detection", "Bottom whitespace threshold"]
        issue["issue_name"] = "Unused bottom page space"
        return
    issue["spacing_subtype"] = "manual_blank_spacing"
    issue["spacing_subtype_label"] = "Manual/blank paragraph spacing"
    issue["spacing_priority"] = 1
    issue["category_description"] = "Manual breaks, blank lines, or paragraph spacing that waste vertical space"


def _locate_issue_citation(entry: dict[str, Any], original_text: str) -> dict[str, int]:
    start_line = int(entry.get("line_number", 1) or 1)
    line_count = max(1, int(entry.get("line_count", 1) or 1))
    default_end_line = start_line + line_count - 1
    lines = [str(line or "").strip() for line in (entry.get("lines") or []) if str(line or "").strip()]
    target = str(original_text or "").strip()

    if not lines or not target:
        return {"line_number": start_line, "line_end_number": default_end_line}

    compact_target = _compact_match_text(target)
    if not compact_target:
        return {"line_number": start_line, "line_end_number": default_end_line}

    for offset in range(len(lines)):
        combined = ""
        for end_offset in range(offset, len(lines)):
            combined += _compact_match_text(lines[end_offset])
            if combined == compact_target:
                return {
                    "line_number": start_line + offset,
                    "line_end_number": start_line + end_offset,
                }
            if len(combined) >= len(compact_target) and compact_target not in combined:
                break

    for offset, line in enumerate(lines):
        compact_line = _compact_match_text(line)
        if compact_target in compact_line or compact_line in compact_target:
            return {
                "line_number": start_line + offset,
                "line_end_number": start_line + offset,
            }

    return {"line_number": start_line, "line_end_number": default_end_line}


def _compact_match_text(text: str) -> str:
    return re.sub(r"[\W_]+", "", str(text or "").lower())


def _line_reference(line_number: Any, line_end_number: Any) -> str:
    start = str(line_number or "-")
    end = str(line_end_number or start)
    if start == end:
        return f"line {start}"
    return f"lines {start}-{end}"


def _format_issue_citation(page_number: int, line_number: int, line_end_number: int, paragraph_number: int) -> str:
    return f"Page {page_number}, {_line_reference(line_number, line_end_number)}, paragraph {paragraph_number}"


def _issue_location_key(issue: dict[str, Any]) -> tuple[int, int]:
    return (
        int(issue.get("page_number", 0) or 0),
        int(issue.get("paragraph_number", 0) or 0),
    )


def _issue_location_text(issue: dict[str, Any]) -> str:
    return _format_issue_citation(
        int(issue.get("page_number", 0) or 0) or 1,
        int(issue.get("line_number", 0) or 0) or 1,
        int(issue.get("line_end_number", issue.get("line_number", 1)) or issue.get("line_number", 1) or 1),
        int(issue.get("paragraph_number", 0) or 0) or 1,
    )


def _build_detection_steps(issue: Issue) -> list[str]:
    issue_type = str(issue.get("issue_type", ""))
    meta = ISSUE_CATALOG.get(issue_type, {})
    configured_steps = meta.get("detection_steps") or []
    if configured_steps:
        return [str(step) for step in configured_steps]
    location = _issue_location_text(issue)

    return [
        f"Reviewed the content at {location}.",
        "Detected a document inefficiency signal using the configured analysis rules.",
        "Confirmed the issue can be corrected without changing the source intent.",
        "Flagged the item for optimization review.",
    ]


def _build_justification(issue: Issue) -> str:
    issue_type = str(issue.get("issue_type", ""))
    original_text = str(issue.get("original_text", "")).strip()
    intro = f"{_issue_location_text(issue)}: "

    if issue_type == "semantic_redundancy":
        duplicate = issue.get("duplicate_of") or {}
        similarity = issue.get("similarity")
        similarity_text = f"{float(similarity) * 100:.1f}%" if similarity is not None else "a high"
        return (
            intro
            + f"This text is a duplicate or near-duplicate of the compared text at page {duplicate.get('page_number', '-')}, "
            f"{_line_reference(duplicate.get('line_number', '-'), duplicate.get('line_end_number'))}, paragraph {duplicate.get('paragraph_number', '-')}. "
            f"The comparison score is {similarity_text}, which indicates that the document repeats the same operational intent in multiple places. "
            "Consolidating the wording into one authoritative statement reduces page count and maintenance effort without removing the underlying instruction."
        )
    if issue_type == "low_information_density":
        word_count = int(issue.get("word_count", 0) or 0)
        unique_ratio = float(issue.get("unique_token_ratio", 0.0) or 0.0)
        entropy = float(issue.get("token_entropy", 0.0) or 0.0)
        return (
            intro
            + f"This paragraph contains {word_count} words but a low concentration of distinct information signals, with unique token ratio {unique_ratio:.2f} and entropy {entropy:.2f}. "
            "Compressing repeated or low-value phrasing should reduce page count while keeping the same instructional meaning."
        )
    if issue_type == "verbosity_wordiness":
        short_paragraph_count = int(issue.get("short_paragraph_count", 0) or 0)
        if short_paragraph_count:
            return (
                intro
                + f"This content is split into {short_paragraph_count} very short points or fragmented lines that appear to express one instruction or idea. "
                "Combining them into one clear sentence should improve readability and reduce unnecessary fragmentation without changing the meaning."
            )
        word_count = int(issue.get("word_count", 0) or 0)
        filler_phrases = issue.get("filler_phrases") or []
        filler_text = f" Filler phrases detected: {', '.join(filler_phrases)}." if filler_phrases else ""
        return (
            intro
            + f"This sentence contains {word_count} words, which is longer than the configured brevity threshold for operational instructions."
            + filler_text
            + " Compressing it will reduce page length while preserving the same meaning, ownership, and required action."
        )
    if issue_type == "structural_misfit":
        structured_line_count = int(issue.get("structured_line_count", 0) or 0)
        repeated_label_count = int(issue.get("repeated_label_count", 0) or 0)
        structure_terms = issue.get("structure_terms") or []
        details = []
        if structured_line_count:
            details.append(f"{structured_line_count} structured line(s)")
        if repeated_label_count:
            details.append(f"{repeated_label_count} repeated label(s)")
        if structure_terms:
            details.append(f"structure terms: {', '.join(structure_terms)}")
        detail_text = "; ".join(details) if details else "dense structured prose"
        return (
            intro
            + f"This content reads like {detail_text} rather than a narrative paragraph. "
            "Converting it into a table or concise list will reduce repeated wording, improve scanability, and preserve all source requirements."
        )
    if issue_type == "table_padding":
        row_sizing_hits = int(issue.get("row_sizing_hits", 0) or 0)
        cell_padding_hits = int(issue.get("cell_padding_hits", 0) or 0)
        padding_hits = int(issue.get("padding_hits", 0) or 0)
        gutter_hits = int(issue.get("gutter_hits", 0) or 0)
        detail = []
        if row_sizing_hits:
            detail.append(f"{row_sizing_hits} row sizing signal(s)")
        if cell_padding_hits:
            detail.append(f"{cell_padding_hits} cell padding signal(s)")
        if gutter_hits and not cell_padding_hits:
            detail.append(f"{gutter_hits} gutter signal(s)")
        if padding_hits and not detail:
            detail.append(f"{padding_hits} padding signal(s)")
        detail_text = ", ".join(detail) if detail else "table spacing signals"
        return (
            intro
            + f"This table shows {detail_text}, indicating that the table layout is looser than necessary. "
            "Reducing row height, cell padding, or wide internal gutters should save page area while preserving the same table content."
        )
    if issue_type == "section_level_duplication":
        duplicate = issue.get("duplicate_of") or {}
        return (
            intro
            + f"This section overlaps with another section at page {duplicate.get('page_number', '-')}, paragraph {duplicate.get('paragraph_number', '-')}. "
            "Consolidating the overlapping sections would reduce repeated explanation while preserving the same section intent and coverage."
        )
    if issue_type == "merge_content":
        merge_kind = str(issue.get("merge_content_kind", "") or "")
        if merge_kind in {"combine_bullets", "combine_lettered_points", "combine_fragmented_points", "combine_action_statements"}:
            bullet_count = int(issue.get("short_bullet_count", 0) or 0)
            return (
                intro
                + f"This location contains {bullet_count} nearby short point(s). "
                "Grouping related micro-points into fewer concise lines should reduce vertical space while preserving each action."
            )
        thin_count = int(issue.get("thin_section_count", 0) or 0)
        return (
            intro
            + f"This document area contains {thin_count} small section(s) with limited body text. "
            "Merging related micro-sections under fewer headings should reduce heading breaks and whitespace without losing content."
        )
    if issue_type == "over_explanation":
        return (
            intro
            + "This text explains a relatively simple concept with more detail than needed for the document goal. "
            "Compressing it should reduce pages while preserving the required instructional meaning."
        )
    if issue_type == "irrelevant_content":
        return (
            intro
            + "This content appears weakly aligned to the document's primary purpose compared with the surrounding sections. "
            "Removing or minimizing it should improve focus and reduce page count."
        )
    if issue_type == "repeated_definitions":
        duplicate = issue.get("duplicate_of") or {}
        return (
            intro
            + f"This term is defined again near page {duplicate.get('page_number', '-')}, paragraph {duplicate.get('paragraph_number', '-')}. "
            "Keeping one authoritative definition reduces duplication and maintenance effort."
        )
    if issue_type == "flow_breaks":
        return (
            intro
            + "This section appears to interrupt the logical topic sequence, which can force later repetition or re-explanation. "
            "Reordering or tightening it should improve flow and reduce redundancy."
        )
    if issue_type == "passive_voice_overuse":
        return (
            intro
            + "This sentence uses passive voice, which can inflate wording and hide responsibility. "
            "Rewriting it in active voice should improve clarity and reduce document length."
        )
    if issue_type == "image_detection" and str(issue.get("image_issue_kind", "")) == "side_by_side":
        return (
            intro
            + "These related images appear close together in the same section and seem small enough to fit side by side. "
            "A two-column layout should reduce vertical space while preserving the same supporting evidence."
        )
    if issue_type == "image_detection" and str(issue.get("image_issue_kind", "")) == "crop":
        removed_fraction = float(issue.get("removed_fraction", 0.0) or 0.0)
        return (
            intro
            + f"This screenshot appears to include blank workspace around the active content. "
            + (f"The generated crop removes about {removed_fraction * 100:.0f}% of the image area while preserving the visible content. " if removed_fraction > 0 else "")
            + "Cropping the blank area should reduce page space without changing the instruction."
        )
    if issue_type == "formatting_inefficiency":
        short_paragraph_count = int(issue.get("short_paragraph_count", 0) or 0)
        blank_paragraph_count = int(issue.get("blank_paragraph_count", 0) or 0)
        if short_paragraph_count:
            return (
                intro
                + f"This location contains {short_paragraph_count} consecutive short standalone lines that likely consume excess vertical space. "
                "Reducing line spacing or merging unnecessary paragraph breaks should save space without changing the content."
            )
        if blank_paragraph_count:
            return (
                intro
                + f"This location contains {blank_paragraph_count} consecutive blank paragraph break(s), which likely creates avoidable whitespace between sections or content blocks. "
                "Reducing the extra spacing should save space without changing the document meaning."
            )
        return (
            intro
            + "This location contains a manual break or blank-space-heavy layout pattern that likely adds avoidable whitespace. "
            "Tightening the layout should reduce page count without changing the underlying instruction."
        )
    return intro + "This issue was flagged as a document inefficiency that can be corrected without changing the source intent."


def _find_duplicate_paragraphs(entries: List[dict]) -> List[Issue]:
    issues: List[Issue] = []
    flagged: set[tuple[int, int]] = set()
    flagged_locations: set[tuple[int, int]] = set()

    candidates = [(index, entry, _normalize(entry.get("text", ""))) for index, entry in enumerate(entries) if not _is_table_like_entry(entry)]
    candidates = [
        (index, entry, text)
        for index, entry, text in candidates
        if len(text.split()) >= 8 or _is_mergeable_point_candidate(entry)
    ]
    if len(candidates) >= 2:
        pairs = _semantic_duplicate_pairs([text for _, _, text in candidates])

        used_candidate_positions: set[int] = set()
        for left_pos, right_pos, score in sorted(pairs, key=lambda pair: pair[2], reverse=True):
            if left_pos in used_candidate_positions or right_pos in used_candidate_positions:
                continue
            used_candidate_positions.update({left_pos, right_pos})

            left_index, left, _ = candidates[left_pos]
            right_index, right, _ = candidates[right_pos]
            pair_key = (left_index, right_index)
            if pair_key in flagged:
                continue
            flagged.add(pair_key)
            flagged_locations.update({_issue_location_key(left), _issue_location_key(right)})

            issues.append(
                _base_issue(
                    left,
                    "semantic_redundancy",
                    left.get("text", ""),
                    f"Review this against paragraph {right.get('paragraph_number')} on page {right.get('page_number')} with section context before merging; if the intent differs by section, keep both and rewrite or cross-reference instead.",
                    similarity=score,
                    llm_decision_required=True,
                    issue_name="Multiple points can be combined into a single point",
                    duplicate_of={
                        "page_number": right.get("page_number"),
                        "line_number": right.get("line_number"),
                        "line_end_number": int(right.get("line_number", 1) or 1) + max(1, int(right.get("line_count", 1) or 1)) - 1,
                        "paragraph_number": right.get("paragraph_number"),
                        "text": right.get("text", ""),
                    },
                )
            )

    issues.extend(_find_mergeable_point_issues(entries, flagged_locations))

    return issues


def _find_mergeable_point_issues(entries: List[dict], flagged_locations: set[tuple[int, int]] | None = None) -> List[Issue]:
    issues: List[Issue] = []
    seen_locations = set(flagged_locations or set())
    for index, entry in enumerate(entries):
        if not _is_mergeable_point_candidate(entry):
            continue
        entry_location = _issue_location_key(entry)
        if entry_location in seen_locations:
            continue

        for next_index in range(index + 1, min(index + 4, len(entries))):
            compare_entry = entries[next_index]
            if _is_heading(compare_entry) or compare_entry.get("is_blank_paragraph"):
                break
            if not _is_mergeable_point_candidate(compare_entry):
                continue
            compare_location = _issue_location_key(compare_entry)
            if compare_location in seen_locations:
                continue
            if not _same_page_or_section(entry, compare_entry):
                continue

            similarity = _mergeable_point_similarity(entry.get("text", ""), compare_entry.get("text", ""))
            if similarity < MERGEABLE_POINT_THRESHOLD:
                continue

            seen_locations.update({entry_location, compare_location})
            issues.append(
                _base_issue(
                    entry,
                    "verbosity_wordiness",
                    entry.get("text", ""),
                    "Small points or short steps written line by line should be combined into one clear sentence when they belong to the same instruction or idea.",
                    similarity=round(similarity, 3),
                    issue_name="Shortening some of the language",
                    mergeable_points=True,
                    short_paragraph_count=2,
                    duplicate_of={
                        "page_number": compare_entry.get("page_number"),
                        "line_number": compare_entry.get("line_number"),
                        "line_end_number": int(compare_entry.get("line_number", 1) or 1) + max(1, int(compare_entry.get("line_count", 1) or 1)) - 1,
                        "paragraph_number": compare_entry.get("paragraph_number"),
                        "text": compare_entry.get("text", ""),
                    },
                )
            )
            break
    return issues


def _semantic_duplicate_pairs(texts: List[str]) -> List[tuple[int, int, float]]:
    model = _load_sentence_transformer(local_files_only=True)
    if model is None:
        return _tfidf_duplicate_pairs(texts)

    try:
        embeddings = model.encode(texts, batch_size=64, convert_to_tensor=True, normalize_embeddings=True)
        scores = embeddings @ embeddings.T
        pairs: list[tuple[int, int, float]] = []
        for left in range(len(texts)):
            for right in range(left + 1, len(texts)):
                raw_score = float(scores[left][right])
                if raw_score < (SEMANTIC_DUPLICATE_THRESHOLD - 0.20):
                    continue
                score = _blended_duplicate_score(texts[left], texts[right], raw_score)
                if score >= SEMANTIC_DUPLICATE_THRESHOLD:
                    pairs.append((left, right, score))
        return pairs
    except Exception:
        return _tfidf_duplicate_pairs(texts)


def _load_sentence_transformer(local_files_only: bool = False):
    global _SEMANTIC_MODEL
    if not SEMANTIC_MODEL_ENABLED:
        return None
    if _SEMANTIC_MODEL is not None:
        return _SEMANTIC_MODEL

    with _SEMANTIC_MODEL_LOCK:
        if _SEMANTIC_MODEL is not None:
            return _SEMANTIC_MODEL
        try:
            sentence_transformers = importlib.import_module("sentence_transformers")
            local_only = local_files_only or not SEMANTIC_MODEL_ALLOW_DOWNLOAD
            _SEMANTIC_MODEL = sentence_transformers.SentenceTransformer(
                SEMANTIC_MODEL_NAME,
                local_files_only=local_only,
            )
            return _SEMANTIC_MODEL
        except Exception:
            return None


def _tfidf_duplicate_pairs(texts: List[str]) -> List[tuple[int, int, float]]:
    try:
        from sklearn.feature_extraction.text import TfidfVectorizer
        from sklearn.metrics.pairwise import cosine_similarity

        vectors = TfidfVectorizer(stop_words="english", ngram_range=(1, 2)).fit_transform(texts)
        matrix = cosine_similarity(vectors)
        pairs: list[tuple[int, int, float]] = []
        for left in range(len(texts)):
            for right in range(left + 1, len(texts)):
                score = _blended_duplicate_score(texts[left], texts[right], float(matrix[left, right]))
                if score >= TFIDF_DUPLICATE_THRESHOLD:
                    pairs.append((left, right, score))
        return pairs
    except Exception:
        pairs = []
        for left in range(len(texts)):
            for right in range(left + 1, len(texts)):
                score = _lexical_similarity(texts[left], texts[right])
                if score >= TFIDF_DUPLICATE_THRESHOLD:
                    pairs.append((left, right, score))
        return pairs


def _blended_duplicate_score(left_text: str, right_text: str, semantic_score: float) -> float:
    lexical_score = _lexical_similarity(left_text, right_text)
    token_overlap = _token_overlap_ratio(left_text, right_text)
    base_semantic = max(float(semantic_score or 0.0), 0.0)
    return (
        (base_semantic * 0.7)
        + (lexical_score * 0.2)
        + (token_overlap * 0.1)
    )


def _lexical_similarity(left_text: str, right_text: str) -> float:
    return SequenceMatcher(None, left_text, right_text).ratio()


def _token_overlap_ratio(left_text: str, right_text: str) -> float:
    left_tokens = set(re.findall(r"\b\w+\b", left_text.lower()))
    right_tokens = set(re.findall(r"\b\w+\b", right_text.lower()))
    if not left_tokens or not right_tokens:
        return 0.0
    overlap = len(left_tokens & right_tokens)
    baseline = min(len(left_tokens), len(right_tokens))
    return overlap / max(baseline, 1)


def _is_mergeable_point_candidate(entry: dict[str, Any]) -> bool:
    if _is_heading(entry) or entry.get("is_blank_paragraph") or _is_table_like_entry(entry):
        return False
    text = _clean_point_text(entry.get("text", ""))
    if not text:
        return False
    word_count = len(text.split())
    if word_count < MERGEABLE_POINT_MIN_WORDS or word_count > MERGEABLE_POINT_MAX_WORDS:
        return False
    if int(entry.get("line_count", 1) or 1) > 3:
        return False
    return True


def _clean_point_text(text: str) -> str:
    return re.sub(r"^\s*([-*]|\d+[.)])\s+", "", str(text or "").strip())


def _mergeable_point_similarity(left_text: str, right_text: str) -> float:
    left_clean = _clean_point_text(left_text)
    right_clean = _clean_point_text(right_text)
    lexical_score = _lexical_similarity(left_clean.lower(), right_clean.lower())
    overlap = _token_overlap_ratio(left_clean, right_clean)
    lead_overlap = _leading_token_overlap(left_clean, right_clean)
    return (lexical_score * 0.45) + (overlap * 0.35) + (lead_overlap * 0.20)


def _leading_token_overlap(left_text: str, right_text: str) -> float:
    left_tokens = re.findall(r"\b\w+\b", left_text.lower())[:6]
    right_tokens = re.findall(r"\b\w+\b", right_text.lower())[:6]
    if not left_tokens or not right_tokens:
        return 0.0
    shared = 0
    for left_token, right_token in zip(left_tokens, right_tokens):
        if left_token != right_token:
            break
        shared += 1
    return shared / max(min(len(left_tokens), len(right_tokens)), 1)


def _same_page_or_section(left: dict[str, Any], right: dict[str, Any]) -> bool:
    same_page = int(left.get("page_number", 0) or 0) == int(right.get("page_number", 0) or 0)
    paragraph_gap = abs(int(left.get("paragraph_number", 0) or 0) - int(right.get("paragraph_number", 0) or 0))
    return same_page and paragraph_gap <= 3


def _find_verbose_sentences(entries: List[dict]) -> List[Issue]:
    return [issue for issue in detect_language_shortening_issues(entries) if issue.get("issue_type") == "verbosity_wordiness"]


def _find_low_information_density(entries: List[dict]) -> List[Issue]:
    return [issue for issue in detect_language_shortening_issues(entries) if issue.get("issue_type") == "low_information_density"]


def _low_information_signal_count(text: str) -> int:
    lowered = str(text or "").lower()
    return sum(1 for phrase in LOW_INFORMATION_FILLER_PHRASES if phrase in lowered)


def _redundant_phrase_count(text: str) -> int:
    lowered = str(text or "").lower()
    return sum(1 for phrase in REDUNDANT_LANGUAGE_PHRASES if phrase in lowered)


def _vague_phrase_count(text: str) -> int:
    lowered = str(text or "").lower()
    return sum(1 for phrase in VAGUE_LANGUAGE_PHRASES if phrase in lowered)


def _concise_suggestion(text: str) -> str:
    suggestion = str(text or "").strip()
    if not suggestion:
        return ""
    for phrase, replacement in CONCISE_REPLACEMENTS.items():
        suggestion = re.sub(rf"\b{re.escape(phrase)}\b", replacement, suggestion, flags=re.IGNORECASE)
    suggestion = re.sub(r"\s{2,}", " ", suggestion).strip(" ,")
    return suggestion


def _wordiness_severity(word_count: int, filler_hits: list[str], vague_hits: list[str]) -> str:
    return "Very High"


def _wordiness_optimization_score(word_count: int, filler_hits: list[str], vague_hits: list[str]) -> int:
    if word_count > HIGH_VERBOSE_WORD_LIMIT:
        return 32
    if word_count > MEDIUM_VERBOSE_WORD_LIMIT:
        return 24 + min(6, len(filler_hits) * 2 + len(vague_hits))
    return 16 + min(6, len(filler_hits) * 2)


def _find_over_explanation(entries: List[dict]) -> List[Issue]:
    return [issue for issue in detect_language_shortening_issues(entries) if issue.get("issue_type") == "over_explanation"]


def _find_irrelevant_content(entries: List[dict]) -> List[Issue]:
    candidates = [
        (index, entry, _normalize(entry.get("text", "")))
        for index, entry in enumerate(entries)
        if not _is_table_like_entry(entry)
    ]
    candidates = [(index, entry, text) for index, entry, text in candidates if len(text.split()) >= 10]
    if len(candidates) < 3:
        return []

    document_objective = _normalize(" ".join(text for _, _, text in candidates[: min(8, len(candidates))]))
    if not document_objective:
        return []

    similarities = []
    for _, _, text in candidates:
        similarities.append(_blended_duplicate_score(text, document_objective, _lexical_similarity(text, document_objective)))
    average_similarity = sum(similarities) / max(len(similarities), 1)

    issues: List[Issue] = []
    for (index, entry, text), similarity in zip(candidates, similarities):
        if similarity <= min(0.34, average_similarity * 0.72):
            issues.append(
                _base_issue(
                    entry,
                    "irrelevant_content",
                    entry.get("text", ""),
                    "Remove or move this low-alignment content unless it is required for the document objective.",
                    objective_similarity=round(similarity, 3),
                )
            )
    return issues


def _find_repeated_definitions(entries: List[dict]) -> List[Issue]:
    definitions: dict[str, tuple[int, dict, str]] = {}
    issues: List[Issue] = []

    for index, entry in enumerate(entries):
        if _is_table_like_entry(entry):
            continue
        text = str(entry.get("text", "") or "").strip()
        match = DEFINITION_RE.match(text)
        if not match:
            continue
        term = _normalize(match.group("term"))
        definition = _normalize(match.group("definition"))
        if len(term.split()) > 8 or len(definition.split()) < 3:
            continue
        previous = definitions.get(term)
        if previous is None:
            definitions[term] = (index, entry, text)
            continue

        previous_index, previous_entry, previous_text = previous
        similarity = _blended_duplicate_score(definition, _normalize(previous_text), _lexical_similarity(definition, _normalize(previous_text)))
        if similarity >= 0.62:
            issues.append(
                _base_issue(
                    entry,
                    "repeated_definitions",
                    text,
                    "Keep one authoritative definition for this term and cross-reference it elsewhere.",
                    similarity=round(similarity, 3),
                    duplicate_of={
                        "page_number": previous_entry.get("page_number"),
                        "line_number": previous_entry.get("line_number"),
                        "line_end_number": int(previous_entry.get("line_number", 1) or 1) + max(1, int(previous_entry.get("line_count", 1) or 1)) - 1,
                        "paragraph_number": previous_entry.get("paragraph_number"),
                        "text": previous_text,
                    },
                )
            )
    return issues


def _find_passive_voice(entries: List[dict]) -> List[Issue]:
    issues: List[Issue] = []
    for entry in entries:
        text = str(entry.get("text", "") or "").strip()
        if not _entry_has_substantive_language_evidence(entry, text):
            continue
        for sentence in _sentences(text):
            if not _passive_sentence_has_actionable_evidence(sentence, []):
                continue
            if _is_passive_sentence(sentence):
                sentence_line_count = _entry_text_line_count(entry, sentence)
                if sentence_line_count < MIN_PASSIVE_VOICE_SOURCE_LINES:
                    continue
                issues.append(
                    _base_issue(
                        entry,
                        "passive_voice",
                        sentence,
                        "Rewrite as a direct active statement by naming who performs the action.",
                        source_line_count=sentence_line_count,
                        detected_source_line_count=sentence_line_count,
                        minimum_source_line_count=MIN_PASSIVE_VOICE_SOURCE_LINES,
                    )
                )
    return issues


def _find_passive_voice_overuse(entries: List[dict]) -> List[Issue]:
    issues: List[Issue] = []
    nlp = _load_spacy_model()
    for entry in entries:
        if _is_table_like_entry(entry):
            continue
        text = str(entry.get("text", "") or "").strip()
        if not _entry_has_substantive_language_evidence(entry, text) and not _has_strong_passive_rewrite_signal(text):
            continue
        if nlp is not None:
            doc = nlp(text)
            sentence_items = [
                (sent.text.strip(), _span_is_passive_sentence(sent) or _has_strong_passive_rewrite_signal(sent.text))
                for sent in doc.sents
                if sent.text.strip()
            ]
        else:
            entry_sentences = _sentences(text)
            sentence_items = [
                (sentence, _is_passive_sentence(sentence) or _has_strong_passive_rewrite_signal(sentence))
                for sentence in entry_sentences
            ]

        entry_sentences = [sentence for sentence, _ in sentence_items]
        passive_sentences = [sentence for sentence, is_passive in sentence_items if is_passive]

        for sentence, is_passive in sentence_items:
            if not is_passive:
                continue
            sentence_line_count = _entry_text_line_count(entry, sentence)
            word_count = len(sentence.split())
            passive_signal_count = len(re.findall(r"\b(is|was|were|are|been|being|be)\b", sentence, re.IGNORECASE))
            filler_signal_count = _low_information_signal_count(sentence)
            strong_passive_signal = _has_strong_passive_rewrite_signal(sentence)
            is_overused_passive = (
                word_count >= 12
                or passive_signal_count >= 2
                or filler_signal_count >= 1
                or strong_passive_signal
                or (len(entry_sentences) >= 2 and len(passive_sentences) >= 2)
            )
            if not is_overused_passive or not _passive_sentence_has_actionable_evidence(sentence, passive_sentences):
                continue
            if sentence_line_count < MIN_PASSIVE_VOICE_SOURCE_LINES:
                continue
            issues.append(
                _base_issue(
                    entry,
                    "passive_voice_overuse",
                    sentence,
                    "Rewrite in active voice with a named owner and shorter wording.",
                    word_count=word_count,
                    passive_signal_count=passive_signal_count,
                    passive_sentence=sentence,
                    source_line_count=sentence_line_count,
                    minimum_source_line_count=MIN_PASSIVE_VOICE_SOURCE_LINES,
                    detected_source_line_count=sentence_line_count,
                )
            )
    return issues


def _find_table_or_list_candidates(entries: List[dict]) -> List[Issue]:
    issues: List[Issue] = []

    for entry in entries:
        text = entry.get("text", "")
        shape = _entry_structure_shape(entry)
        structured_lines = shape["structured_lines"]
        repeated_labels = shape["repeated_labels"]
        role_step_words = shape["role_step_words"]

        if len(structured_lines) >= 3 or len(repeated_labels) >= 3:
            issues.append(
                _base_issue(
                    entry,
                    "structural_misfit",
                    text,
                    "Convert structured data into a table with clear headers, or break dense content into tight bullet points.",
                    structured_line_count=len(structured_lines),
                    repeated_label_count=len(repeated_labels),
                    exclusive_structural_misfit=True,
                )
            )
        elif len(text.split()) >= 45 and role_step_words and (text.count(",") + text.count(";")) >= 4:
            issues.append(
                _base_issue(
                    entry,
                    "structural_misfit",
                    text,
                    "Break this roles, steps, or comparison content into a table or concise list.",
                    structure_terms=sorted({word.lower() for word in role_step_words}),
                    exclusive_structural_misfit=True,
                )
            )

    issues.extend(_find_table_structural_conversion_issues(entries))
    return issues


def _find_table_structural_conversion_issues(entries: List[dict]) -> List[Issue]:
    source_path = ""
    for entry in entries:
        source_path = str(entry.get("source_path", "") or "").strip()
        if source_path:
            break
    if not source_path:
        return []
    path = Path(source_path)
    if not path.is_file():
        return []
    if path.suffix.lower() == ".docx":
        return _find_docx_table_structural_conversion_issues(path)
    if path.suffix.lower() == ".pdf":
        return _find_pdf_table_structural_conversion_issues(path)
    return []


def _find_table_padding_issues(entries: List[dict]) -> List[Issue]:
    source_path = ""
    for entry in entries:
        source_path = str(entry.get("source_path", "") or "").strip()
        if source_path:
            break
    if not source_path:
        return []
    path = Path(source_path)
    if not path.is_file():
        return []
    if path.suffix.lower() == ".docx":
        return _find_docx_table_padding_issues(path)
    if path.suffix.lower() == ".pdf":
        return _find_pdf_table_padding_issues(path)
    return []


def _synthetic_issue_entry(page_number: int, paragraph_number: int, text: str) -> dict[str, Any]:
    return {
        "page_number": max(1, int(page_number or 1)),
        "line_number": 1,
        "paragraph_number": max(1, int(paragraph_number or 1)),
        "line_count": 1,
        "text": text,
        "lines": [text],
    }


def _find_docx_table_structural_conversion_issues(path: Path) -> List[Issue]:
    try:
        from docx import Document
    except Exception:
        return []

    issues: List[Issue] = []
    try:
        doc = Document(str(path))
    except Exception:
        return []

    for table_index, table in enumerate(doc.tables, start=1):
        matrix = _normalize_table_matrix([[cell.text for cell in row.cells] for row in table.rows])
        issues.extend(_table_structural_issues_from_matrix(matrix, table_index=table_index, page_number=1))
    return issues


def _find_pdf_table_structural_conversion_issues(path: Path) -> List[Issue]:
    try:
        import pdfplumber
    except Exception:
        return []

    issues: List[Issue] = []
    seen_signatures: set[tuple[Any, ...]] = set()
    try:
        with pdfplumber.open(str(path)) as pdf:
            for page_number, page in enumerate(pdf.pages, start=1):
                try:
                    tables = page.extract_tables() or []
                except Exception:
                    tables = []
                for table_index, table in enumerate(tables, start=1):
                    matrix = _normalize_table_matrix(table)
                    signature = _table_matrix_signature(matrix)
                    if signature in seen_signatures:
                        continue
                    seen_signatures.add(signature)
                    issues.extend(
                        _table_structural_issues_from_matrix(
                            matrix,
                            table_index=table_index,
                            page_number=page_number,
                        )
                    )
    except Exception:
        return []
    return issues


def _normalize_table_matrix(rows: list[list[Any]]) -> list[list[str]]:
    normalized: list[list[str]] = []
    for row in rows:
        cells = [re.sub(r"\s+", " ", str(cell or "").strip()) for cell in row]
        while cells and not cells[-1]:
            cells.pop()
        if any(cells):
            normalized.append(cells)
    if not normalized:
        return []
    max_width = max(len(row) for row in normalized)
    return [row + [""] * (max_width - len(row)) for row in normalized]


def _table_matrix_signature(matrix: list[list[str]]) -> tuple[Any, ...]:
    return tuple(tuple(_normalize(cell)[:60] for cell in row[:8]) for row in matrix[:12])


def _table_structural_issues_from_matrix(matrix: list[list[str]], *, table_index: int, page_number: int) -> list[Issue]:
    if not _table_matrix_has_enough_text(matrix) or _table_is_approval_metadata(matrix):
        return []

    issues: list[Issue] = []
    paragraph_candidate = _table_to_paragraph_candidate(matrix)
    if paragraph_candidate:
        label = _table_evidence_label("Table to paragraph conversion", table_index, matrix)
        issues.append(
            _base_issue(
                _synthetic_issue_entry(page_number, table_index, label),
                "structural_misfit",
                label,
                "Convert this compact label-value table into one concise paragraph or sentence because the table structure adds more space than meaning.",
                issue_name="Table to paragraph conversion",
                severity="High",
                structural_misfit_kind="table_to_paragraph",
                table_row_count=paragraph_candidate["row_count"],
                table_column_count=paragraph_candidate["column_count"],
                table_non_empty_cell_count=paragraph_candidate["non_empty_cell_count"],
                recommendation="Rewrite the small label-value table as compact prose while preserving every label and value.",
                exclusive_structural_misfit=True,
            )
        )

    reversal_candidate = _table_reversal_candidate(matrix)
    if reversal_candidate:
        label = _table_evidence_label("Table reversal opportunity", table_index, matrix)
        issues.append(
            _base_issue(
                _synthetic_issue_entry(page_number, table_index, label),
                "structural_misfit",
                label,
                "Reverse this table orientation so column headings become first-column labels and the content uses a narrower, more readable layout.",
                issue_name="Table reversal opportunity",
                severity="High",
                structural_misfit_kind="table_reversal",
                table_row_count=reversal_candidate["row_count"],
                table_column_count=reversal_candidate["column_count"],
                table_non_empty_cell_count=reversal_candidate["non_empty_cell_count"],
                recommendation="Transpose the wide table into a vertical label-value layout to reduce horizontal spread and avoid wasted page width.",
                exclusive_structural_misfit=True,
            )
        )
    return issues


def _table_matrix_has_enough_text(matrix: list[list[str]]) -> bool:
    non_empty = [cell for row in matrix for cell in row if cell.strip()]
    return len(non_empty) >= 4 and sum(len(cell.split()) for cell in non_empty) >= 8


def _table_to_paragraph_candidate(matrix: list[list[str]]) -> dict[str, int] | None:
    row_count = len(matrix)
    column_count = max((len(row) for row in matrix), default=0)
    non_empty_cells = [cell for row in matrix for cell in row if cell.strip()]
    if not (2 <= row_count <= 7 and 2 <= column_count <= 3):
        return None
    if len(non_empty_cells) > 14:
        return None
    if _table_contains_long_cell(matrix, max_words=18):
        return None

    first_col = [row[0] for row in matrix if row and row[0].strip()]
    if len(first_col) < 2:
        return None
    label_like = sum(1 for cell in first_col if _table_cell_looks_like_label(cell))
    sparse_header = _table_first_row_looks_like_header(matrix) and row_count <= 4
    if label_like >= max(2, len(first_col) - 1) or sparse_header:
        return {
            "row_count": row_count,
            "column_count": column_count,
            "non_empty_cell_count": len(non_empty_cells),
        }
    return None


def _table_reversal_candidate(matrix: list[list[str]]) -> dict[str, int] | None:
    row_count = len(matrix)
    column_count = max((len(row) for row in matrix), default=0)
    non_empty_cells = [cell for row in matrix for cell in row if cell.strip()]
    if not (2 <= row_count <= 4 and column_count >= 5):
        return None
    if _table_contains_long_cell(matrix, max_words=16):
        return None
    if len(non_empty_cells) < column_count * 2:
        return None
    header_score = sum(1 for cell in matrix[0] if _table_cell_looks_like_label(cell))
    if header_score >= max(4, int(column_count * 0.65)):
        return {
            "row_count": row_count,
            "column_count": column_count,
            "non_empty_cell_count": len(non_empty_cells),
        }
    return None


def _table_first_row_looks_like_header(matrix: list[list[str]]) -> bool:
    if not matrix:
        return False
    first_row = [cell for cell in matrix[0] if cell.strip()]
    return len(first_row) >= 2 and sum(1 for cell in first_row if _table_cell_looks_like_label(cell)) >= len(first_row) - 1


def _table_cell_looks_like_label(cell: str) -> bool:
    text = str(cell or "").strip().strip(":")
    if not text:
        return False
    words = text.split()
    if len(words) > 5:
        return False
    if re.search(r"\d{2,}|[/@]", text):
        return False
    return bool(re.search(r"[A-Za-z]", text))


def _table_contains_long_cell(matrix: list[list[str]], *, max_words: int) -> bool:
    return any(len(cell.split()) > max_words for row in matrix for cell in row if cell.strip())


def _table_is_approval_metadata(matrix: list[list[str]]) -> bool:
    text = " ".join(cell.lower() for row in matrix for cell in row if cell.strip())
    signals = {"prepared by", "reviewed by", "approved by", "signature", "date & time", "printed by", "copy no"}
    return sum(1 for signal in signals if signal in text) >= 2


def _table_evidence_label(issue_name: str, table_index: int, matrix: list[list[str]]) -> str:
    rows = [" | ".join(cell for cell in row if cell.strip()) for row in matrix[:4]]
    preview = " / ".join(row for row in rows if row)
    return f"[Table {table_index}] {issue_name}: {preview[:220]}"


def _find_docx_table_padding_issues(path: Path) -> List[Issue]:
    try:
        from docx import Document
        from docx.oxml.ns import qn
    except Exception:
        return []

    def margin_twips(node) -> int | None:
        if node is None:
            return None
        raw = node.get(qn("w:w")) or node.get("w:w") or node.get("w")
        if raw is None:
            return None
        try:
            return int(raw)
        except Exception:
            return None

    pad_threshold_twips = 72
    row_height_threshold_points = 24.0
    doc = Document(str(path))
    issues: List[Issue] = []
    for table_index, table in enumerate(doc.tables, start=1):
        matrix = _normalize_table_matrix([[cell.text for cell in row.cells] for row in table.rows])
        if _table_is_approval_metadata(matrix):
            continue

        cell_padding_hits = 0
        row_sizing_hits = 0
        samples: list[str] = []
        tcm = table._tbl.tblPr.find(qn("w:tblCellMar")) if table._tbl is not None and table._tbl.tblPr is not None else None
        if tcm is not None:
            for side in ("w:top", "w:left", "w:bottom", "w:right"):
                node = tcm.find(qn(side))
                tw = margin_twips(node)
                if tw is not None and tw >= pad_threshold_twips:
                    cell_padding_hits += 1
                    if len(samples) < 4:
                        samples.append(f"default {side.split(':')[-1]} margin ~{tw} twips")
        for row in table.rows[:20]:
            row_height = getattr(row, "height", None)
            row_height_points = float(getattr(row_height, "pt", 0.0) or 0.0) if row_height is not None else 0.0
            row_words = sum(len((cell.text or "").split()) for cell in row.cells)
            if row_height_points >= row_height_threshold_points and row_words <= max(16, len(row.cells) * 6):
                row_sizing_hits += 1
                if len(samples) < 8:
                    samples.append(f"row height ~{row_height_points:.1f}pt for compact row text")
            for cell in row.cells:
                tc_pr = cell._tc.tcPr
                if tc_pr is None:
                    continue
                tc_mar = tc_pr.find(qn("w:tcMar"))
                if tc_mar is None:
                    continue
                for side in ("w:top", "w:left", "w:bottom", "w:right"):
                    node = tc_mar.find(qn(side))
                    tw = margin_twips(node)
                    if tw is not None and tw >= pad_threshold_twips:
                        cell_padding_hits += 1
                        if len(samples) < 8:
                            preview = (cell.text or "").strip().replace("\n", " ")[:36]
                            samples.append(f"{side.split(':')[-1]} margin ~{tw} twips in '{preview}'")
        total_hits = cell_padding_hits + row_sizing_hits
        if total_hits < 2:
            continue
        issue_name = _table_padding_issue_name(row_sizing_hits, cell_padding_hits)
        label = f"[Table {table_index}] " + ("; ".join(samples) if samples else issue_name)
        issues.append(
            _base_issue(
                _synthetic_issue_entry(1, table_index, label),
                "table_padding",
                label,
                _table_padding_action(row_sizing_hits, cell_padding_hits),
                issue_name=issue_name,
                severity="High",
                padding_hits=total_hits,
                cell_padding_hits=cell_padding_hits,
                row_sizing_hits=row_sizing_hits,
                table_padding_kind=_table_padding_kind(row_sizing_hits, cell_padding_hits),
                padding_threshold_twips=pad_threshold_twips,
                row_height_threshold_points=row_height_threshold_points,
                recommendation=_table_padding_recommendation(row_sizing_hits, cell_padding_hits),
            )
        )
    return issues


def _find_pdf_table_padding_issues(path: Path) -> List[Issue]:
    try:
        import pdfplumber
    except Exception:
        return []

    grouped_candidates: dict[tuple[Any, ...], dict[str, Any]] = {}
    try:
        with pdfplumber.open(str(path)) as pdf:
            for page_number, page in enumerate(pdf.pages, start=1):
                try:
                    tables = page.find_tables() or []
                except Exception:
                    tables = []
                for table_index, table in enumerate(tables, start=1):
                    rows = table.rows or []
                    gutter_hits = 0
                    row_sizing_hits = 0
                    samples: list[str] = []
                    page_words = page.extract_words() or []
                    for row in rows[: min(15, len(rows))]:
                        cells = [cell for cell in row.cells if cell]
                        if not cells:
                            continue
                        if len(cells) < 2:
                            y0 = min(float(cell[1]) for cell in cells)
                            y1 = max(float(cell[3]) for cell in cells)
                            row_height = y1 - y0
                            words_in_row = [
                                word for word in page_words
                                if float(word.get("top", 0.0) or 0.0) >= y0 - 0.5
                                and float(word.get("bottom", 0.0) or 0.0) <= y1 + 0.5
                            ]
                            if words_in_row:
                                avg_word_height = sum(
                                    max(0.1, float(word.get("bottom", 0.0) or 0.0) - float(word.get("top", 0.0) or 0.0))
                                    for word in words_in_row
                                ) / len(words_in_row)
                                if row_height >= avg_word_height * 1.32 and (row_height - avg_word_height) >= 3.0:
                                    row_sizing_hits += 1
                                    if len(samples) < 8:
                                        samples.append(
                                            f"row height ~{row_height:.1f}pt vs text ~{avg_word_height:.1f}pt on page {page_number}"
                                        )
                            continue
                        cells = sorted(cells, key=lambda cell: float(cell[0]))
                        y0 = min(float(cell[1]) for cell in cells)
                        y1 = max(float(cell[3]) for cell in cells)
                        row_height = y1 - y0
                        words_in_row = [
                            word for word in page_words
                            if float(word.get("top", 0.0) or 0.0) >= y0 - 0.5
                            and float(word.get("bottom", 0.0) or 0.0) <= y1 + 0.5
                        ]
                        if words_in_row:
                            avg_word_height = sum(
                                max(0.1, float(word.get("bottom", 0.0) or 0.0) - float(word.get("top", 0.0) or 0.0))
                                for word in words_in_row
                            ) / len(words_in_row)
                            if row_height >= avg_word_height * 1.32 and (row_height - avg_word_height) >= 3.0:
                                row_sizing_hits += 1
                                if len(samples) < 8:
                                    samples.append(
                                        f"row height ~{row_height:.1f}pt vs text ~{avg_word_height:.1f}pt on page {page_number}"
                                    )
                        for idx in range(len(cells) - 1):
                            left = cells[idx]
                            right = cells[idx + 1]
                            gap = float(right[0]) - float(left[2])
                            left_w = max(1.0, float(left[2]) - float(left[0]))
                            right_w = max(1.0, float(right[2]) - float(right[0]))
                            ref_w = 0.5 * (left_w + right_w)
                            if gap >= 6.0 and gap / ref_w >= 0.12:
                                gutter_hits += 1
                                if len(samples) < 8:
                                    samples.append(
                                        f"internal gutter ~{gap:.1f}pt between adjacent cells on page {page_number}"
                                    )
                    total_hits = gutter_hits + row_sizing_hits
                    if total_hits < 4:
                        continue
                    row_shape = tuple(
                        len([cell for cell in row.cells if cell])
                        for row in rows[: min(6, len(rows))]
                    )
                    bbox = getattr(table, "bbox", None) or (0.0, 0.0, 0.0, 0.0)
                    signature = (
                        len(rows),
                        row_shape,
                        round(float(bbox[0]) / 10.0) * 10,
                        round(float(bbox[1]) / 10.0) * 10,
                        round(float(bbox[2]) / 10.0) * 10,
                        round(float(bbox[3]) / 10.0) * 10,
                    )
                    bucket = grouped_candidates.setdefault(
                        signature,
                        {
                            "first_page": page_number,
                            "table_index": table_index,
                            "pages": [],
                            "gutter_hits": 0,
                            "padding_hits": 0,
                            "cell_padding_hits": 0,
                            "row_sizing_hits": 0,
                            "samples": [],
                        },
                    )
                    bucket["pages"].append(page_number)
                    bucket["gutter_hits"] += gutter_hits
                    bucket["padding_hits"] += total_hits
                    bucket["cell_padding_hits"] += gutter_hits
                    bucket["row_sizing_hits"] += row_sizing_hits
                    for sample in samples:
                        if sample not in bucket["samples"] and len(bucket["samples"]) < 8:
                            bucket["samples"].append(sample)
    except Exception:
        return []
    issues: List[Issue] = []
    for bucket in sorted(
        grouped_candidates.values(),
        key=lambda item: (item["padding_hits"] + item["gutter_hits"], len(item["pages"])),
        reverse=True,
    )[:8]:
        pages = sorted(set(int(page) for page in bucket["pages"]))
        page_label = ", ".join(str(page) for page in pages[:6])
        if len(pages) > 6:
            page_label += f", +{len(pages) - 6} more"
        sample_text = "; ".join(bucket["samples"]) if bucket["samples"] else "loose internal table spacing detected"
        label = f"[PDF table pattern on pages {page_label}] {sample_text}"
        issue_name = _table_padding_issue_name(bucket["row_sizing_hits"], bucket["cell_padding_hits"])
        issues.append(
            _base_issue(
                _synthetic_issue_entry(bucket["first_page"], bucket["table_index"], label),
                "table_padding",
                label,
                _table_padding_action(bucket["row_sizing_hits"], bucket["cell_padding_hits"]),
                issue_name=issue_name,
                severity="High",
                gutter_hits=bucket["gutter_hits"],
                padding_hits=bucket["padding_hits"],
                cell_padding_hits=bucket["cell_padding_hits"],
                row_sizing_hits=bucket["row_sizing_hits"],
                table_padding_kind=_table_padding_kind(bucket["row_sizing_hits"], bucket["cell_padding_hits"]),
                recommendation=_table_padding_recommendation(bucket["row_sizing_hits"], bucket["cell_padding_hits"]),
            )
        )
    return issues


def _table_padding_kind(row_sizing_hits: int, cell_padding_hits: int) -> str:
    if row_sizing_hits > 0 and cell_padding_hits > 0:
        return "row_sizing_and_cell_padding"
    if row_sizing_hits > 0:
        return "row_sizing"
    return "cell_padding"


def _table_padding_issue_name(row_sizing_hits: int, cell_padding_hits: int) -> str:
    kind = _table_padding_kind(row_sizing_hits, cell_padding_hits)
    if kind == "row_sizing":
        return "Table row sizing can be optimized"
    if kind == "cell_padding":
        return "Table cell padding can be optimized"
    return "Table row sizing and cell padding can be optimized"


def _table_padding_action(row_sizing_hits: int, cell_padding_hits: int) -> str:
    kind = _table_padding_kind(row_sizing_hits, cell_padding_hits)
    if kind == "row_sizing":
        return "Reduce oversized table row heights so rows fit the text more tightly while keeping readability."
    if kind == "cell_padding":
        return "Reduce table cell margins or internal gutter spacing so the table uses less page area while keeping the same content."
    return "Reduce oversized row heights and cell padding so the table uses less page area while keeping the same content."


def _table_padding_recommendation(row_sizing_hits: int, cell_padding_hits: int) -> str:
    kind = _table_padding_kind(row_sizing_hits, cell_padding_hits)
    if kind == "row_sizing":
        return "Tighten table row heights and remove row slack unless print/readability rules require extra vertical space."
    if kind == "cell_padding":
        return "Tighten default cell margins, per-cell padding, and wide internal gutters where needed."
    return "Tighten row heights, default cell margins, per-cell padding, and wide internal gutters where needed."


def _find_fragmented_sections(entries: List[dict]) -> List[Issue]:
    headings = [index for index, entry in enumerate(entries) if _is_heading(entry)]
    issues: List[Issue] = []

    for heading_pos, entry_index in enumerate(headings):
        heading = entries[entry_index]
        next_index = headings[heading_pos + 1] if heading_pos + 1 < len(headings) else len(entries)
        body_entries = [entry for entry in entries[entry_index + 1 : next_index] if entry.get("text", "").strip()]
        body_line_count = sum(max(1, int(entry.get("line_count", 1) or 1)) for entry in body_entries)
        heading_depth = _heading_depth(heading)

        if body_entries and body_line_count < 3:
            issues.append(
                _base_issue(
                    heading,
                    "fragmented_section",
                    _section_preview(heading, body_entries),
                    "Merge this small section into its parent or adjacent section and remove orphaned subsections.",
                    body_line_count=body_line_count,
                )
            )

        if heading_depth > 3:
            issues.append(
                _base_issue(
                    heading,
                    "deep_heading_structure",
                    heading.get("text", ""),
                    "Flatten heading depth to a maximum of 2-3 levels to reduce whitespace and page breaks.",
                    heading_depth=heading_depth,
                )
            )

    return issues


def _find_merge_content_issues(entries: List[dict]) -> List[Issue]:
    issues = _find_combine_bullet_issues(entries)
    issues.extend(_find_lettered_point_merge_issues(entries))
    issues.extend(_find_inline_lettered_point_merge_issues(entries))
    issues.extend(_find_roman_structured_point_merge_issues(entries))
    issues.extend(_find_short_action_merge_issues(entries))
    return issues


def _find_inline_lettered_point_merge_issues(entries: List[dict]) -> List[Issue]:
    issues: List[Issue] = []
    for entry in entries:
        if (
            entry.get("is_blank_paragraph")
            or _is_heading(entry)
            or _is_visual_gap_boundary_entry(entry)
        ):
            continue
        text = str(entry.get("text", "") or "").strip()
        if not text:
            continue
        points = _inline_lettered_points(text)
        if len(points) < MERGE_CONTENT_MIN_LETTERED_RUN:
            continue
        run: list[tuple[str, str]] = []
        for marker, point_text in points:
            if not point_text or _word_count(point_text) > INLINE_LETTERED_POINT_WORD_LIMIT:
                if len(run) >= MERGE_CONTENT_MIN_LETTERED_RUN:
                    break
                run = []
                continue
            if run and ord(marker) != ord(run[-1][0]) + 1:
                if len(run) >= MERGE_CONTENT_MIN_LETTERED_RUN:
                    break
                run = []
            run.append((marker, point_text))
        if len(run) < MERGE_CONTENT_MIN_LETTERED_RUN:
            continue
        preview = " ".join(f"{marker}. {point}" for marker, point in run)
        issues.append(
            _base_issue(
                entry,
                "merge_content",
                preview,
                "Merge these inline lettered micro-points into one concise point or compact summary while preserving each action.",
                issue_name="Inline lettered points can be merged",
                severity="Very High",
                merge_content_kind="combine_lettered_points",
                short_bullet_count=len(run),
                suggested_text=_inline_lettered_points_suggestion(run),
                optimization_score=min(40, 18 + len(run) * 4),
            )
        )
    return issues


def _find_roman_structured_point_merge_issues(entries: List[dict]) -> List[Issue]:
    issues: List[Issue] = []
    current_run: list[dict] = []
    current_section_key = ""

    def flush_run() -> None:
        nonlocal current_run, current_section_key
        if len(current_run) >= MERGE_CONTENT_MIN_LETTERED_RUN and _roman_points_are_sequential_run(current_run):
            first = current_run[0]
            preview = "\n".join(
                str(entry.get("text", "") or "").strip()
                for entry in current_run[:6]
                if str(entry.get("text", "") or "").strip()
            )
            issues.append(
                _base_issue(
                    first,
                    "merge_content",
                    preview,
                    "Merge these short roman-numbered points into one concise instruction or compact grouped point without changing required details.",
                    issue_name="Short roman points can be merged",
                    severity="Very High",
                    merge_content_kind="combine_roman_points",
                    short_bullet_count=len(current_run),
                    suggested_text=_combine_bullet_suggestion(current_run),
                    optimization_score=min(42, 18 + len(current_run) * 4),
                )
            )
        current_run = []
        current_section_key = ""

    for index, entry in enumerate(entries):
        text = str(entry.get("text", "") or "").strip()
        if (
            not text
            or entry.get("is_blank_paragraph")
            or _is_heading(entry)
            or _is_visual_gap_boundary_entry(entry)
        ):
            flush_run()
            continue
        if _is_short_roman_point(text):
            section_key = _section_number_for_entry(entries, index) or f"page:{int(entry.get('page_number', 0) or 0)}"
            if current_run and section_key != current_section_key:
                flush_run()
            current_section_key = section_key
            current_run.append(entry)
            continue
        if current_run and _is_point_continuation_line(text):
            _append_text_to_merge_run_entry(current_run[-1], text, entry)
            continue
        flush_run()

    flush_run()
    return issues


def _find_lettered_point_merge_issues(entries: List[dict]) -> List[Issue]:
    issues: List[Issue] = []
    current_run: list[dict] = []
    current_section_key = ""

    def flush_run() -> None:
        nonlocal current_run, current_section_key
        if len(current_run) >= MERGE_CONTENT_MIN_LETTERED_RUN:
            first = current_run[0]
            preview_lines = [str(entry.get("text", "") or "").strip() for entry in current_run[:6]]
            preview = "\n".join(line for line in preview_lines if line)
            issues.append(
                _base_issue(
                    first,
                    "merge_content",
                    preview,
                    "Merge these short lettered points into one concise point while preserving each action and condition.",
                    issue_name="Short lettered points can be merged",
                    severity="Very High",
                    merge_content_kind="combine_lettered_points",
                    short_bullet_count=len(current_run),
                    suggested_text=_combine_bullet_suggestion(current_run),
                    optimization_score=min(40, 18 + len(current_run) * 4),
                )
            )
        current_run = []
        current_section_key = ""

    for index, entry in enumerate(entries):
        text = str(entry.get("text", "") or "").strip()
        if (
            not text
            or entry.get("is_blank_paragraph")
            or _is_heading(entry)
            or _is_visual_gap_boundary_entry(entry)
        ):
            flush_run()
            continue
        if _is_short_lettered_point(text):
            section_key = _section_number_for_entry(entries, index) or f"page:{int(entry.get('page_number', 0) or 0)}"
            if current_run and (section_key != current_section_key or not _lettered_points_are_sequential(current_run[-1], entry)):
                flush_run()
            current_section_key = section_key
            current_run.append(entry)
            continue
        if current_run and _is_point_continuation_line(text):
            _append_text_to_merge_run_entry(current_run[-1], text, entry)
            continue
        if current_run and _is_table_responsibility_cell(text):
            continue
        flush_run()

    flush_run()
    return issues


def _find_combine_bullet_issues(entries: List[dict]) -> List[Issue]:
    issues: List[Issue] = []
    current_run: list[dict] = []
    current_section_key = ""

    def flush_run() -> None:
        nonlocal current_run, current_section_key
        if _merge_run_is_actionable(current_run):
            first = current_run[0]
            preview_lines = [str(entry.get("text", "") or "").strip() for entry in current_run[:8]]
            preview = "\n".join(line for line in preview_lines if line)
            merge_kind = _merge_content_kind(current_run)
            issues.append(
                _base_issue(
                    first,
                    "merge_content",
                    preview,
                    "Merge these fragmented short points into one clear single point, or at most two concise points, with fewer total words.",
                    issue_name="Fragmented short points can be merged",
                    severity="Very High",
                    merge_content_kind=merge_kind,
                    short_bullet_count=len(current_run),
                    suggested_text=_combine_bullet_suggestion(current_run),
                    optimization_score=min(40, 16 + len(current_run) * 4),
                )
            )
        current_run = []
        current_section_key = ""

    for index, entry in enumerate(entries):
        text = str(entry.get("text", "") or "").strip()
        if (
            not text
            or entry.get("is_blank_paragraph")
            or _is_heading(entry)
            or _is_table_like_entry(entry)
            or _is_visual_gap_boundary_entry(entry)
        ):
            flush_run()
            continue
        if _is_short_fragmented_point(text):
            section_key = _merge_point_section_key(entries, index, entry, text)
            if current_run and section_key != current_section_key:
                flush_run()
            current_section_key = section_key
            current_run.append(entry)
            continue
        flush_run()

    flush_run()
    return issues


def _find_short_action_merge_issues(entries: List[dict]) -> List[Issue]:
    issues: List[Issue] = []
    current_run: list[dict] = []
    current_section_key = ""

    def flush_run() -> None:
        nonlocal current_run, current_section_key
        if len(current_run) >= MERGE_CONTENT_MIN_ACTION_RUN:
            first = current_run[0]
            preview_lines = [str(entry.get("text", "") or "").strip() for entry in current_run[:8]]
            preview = "\n".join(line for line in preview_lines if line)
            issues.append(
                _base_issue(
                    first,
                    "merge_content",
                    preview,
                    "Merge these short repeated action statements into one concise paragraph or compact grouped point without changing responsibilities.",
                    issue_name="Short action statements can be merged",
                    severity="Very High",
                    merge_content_kind="combine_action_statements",
                    short_bullet_count=len(current_run),
                    suggested_text=_combine_bullet_suggestion(current_run),
                    optimization_score=min(42, 18 + len(current_run) * 4),
                )
            )
        current_run = []
        current_section_key = ""

    for index, entry in enumerate(entries):
        text = str(entry.get("text", "") or "").strip()
        if (
            not text
            or entry.get("is_blank_paragraph")
            or _is_heading(entry)
            or _is_table_like_entry(entry)
            or _is_visual_gap_boundary_entry(entry)
        ):
            flush_run()
            continue

        if _is_short_action_statement(text):
            section_key = _section_number_for_entry(entries, index) or f"page:{int(entry.get('page_number', 0) or 0)}"
            if current_run and section_key != current_section_key:
                flush_run()
            current_section_key = section_key
            current_run.append(entry)
            continue
        flush_run()

    flush_run()
    return issues


def _is_short_action_statement(text: str) -> bool:
    stripped = str(text or "").strip()
    if _is_short_fragmented_point(stripped):
        return False
    if _word_count(stripped) > MERGE_CONTENT_ACTION_WORD_LIMIT:
        return False
    return bool(
        re.match(
            r"^(?:to\s+|shall\s+|ensure\s+|verify\s+|record\s+|provide\s+|initiate\s+|create\s+|assign\s+|execute\s+)",
            stripped,
            flags=re.IGNORECASE,
        )
    )


def _is_short_roman_or_structured_point(text: str) -> bool:
    stripped = str(text or "").strip()
    if not stripped:
        return False
    point_text = _strip_point_marker(stripped)
    if ROMAN_POINT_RE.match(stripped) and _word_count(point_text) <= 24:
        return True
    return bool(
        re.match(
            r"^(?:root causes?|immediate action/correction|related events?|scar|capa|attachments?)\b",
            point_text,
            flags=re.IGNORECASE,
        )
        and _word_count(point_text) <= 28
    )


def _is_short_roman_point(text: str) -> bool:
    stripped = str(text or "").strip()
    if not stripped or not ROMAN_POINT_RE.match(stripped):
        return False
    point_text = _strip_point_marker(stripped)
    return 2 <= _word_count(point_text) <= 24


def _is_point_continuation_line(text: str) -> bool:
    stripped = str(text or "").strip()
    if not stripped:
        return False
    if LETTERED_POINT_RE.match(stripped) or ROMAN_POINT_RE.match(stripped) or SHORT_BULLET_RE.match(stripped):
        return False
    if _is_heading({"text": stripped}) or _is_document_metadata_text(stripped):
        return False
    word_count = _word_count(stripped)
    if word_count <= 0 or word_count > 18:
        return False
    return bool(re.match(r"^[A-Z0-9(]", stripped)) or word_count <= 12


def _append_text_to_merge_run_entry(target_entry: dict[str, Any], text: str, source_entry: dict[str, Any]) -> None:
    existing = str(target_entry.get("text", "") or "").strip()
    continuation = str(text or "").strip()
    if not continuation:
        return
    target_entry["text"] = f"{existing} {continuation}".strip() if existing else continuation
    target_entry["line_count"] = int(target_entry.get("line_count", 1) or 1) + int(source_entry.get("line_count", 1) or 1)
    if source_entry.get("line_end_number"):
        target_entry["line_end_number"] = source_entry.get("line_end_number")


def _roman_point_marker(text: str) -> str:
    match = re.match(r"^\s*([ivx]+)[\.)]\s+", str(text or "").strip(), re.IGNORECASE)
    return match.group(1).lower() if match else ""


def _roman_marker_value(marker: str) -> int:
    values = {"i": 1, "v": 5, "x": 10}
    total = 0
    previous = 0
    for char in reversed(str(marker or "").lower()):
        value = values.get(char, 0)
        if value < previous:
            total -= value
        else:
            total += value
            previous = value
    return total


def _roman_points_are_sequential_run(run: list[dict]) -> bool:
    markers = [_roman_point_marker(str(entry.get("text", "") or "")) for entry in run]
    if len(markers) < MERGE_CONTENT_MIN_LETTERED_RUN or any(not marker for marker in markers):
        return False
    values = [_roman_marker_value(marker) for marker in markers]
    return all(value > 0 for value in values) and all(
        current == previous + 1
        for previous, current in zip(values, values[1:])
    )


def _is_structured_continuation_point(text: str) -> bool:
    stripped = str(text or "").strip()
    if not stripped:
        return False
    if _word_count(stripped) > 18:
        return False
    return bool(
        re.search(
            r"\b(?:cause type|actions taken|related qms record|supplier corrective action|corrective action|scar)\b",
            stripped,
            re.IGNORECASE,
        )
    )


def _is_short_bullet_line(text: str) -> bool:
    stripped = str(text or "").strip()
    if not SHORT_BULLET_RE.match(stripped):
        return False
    return len(stripped.split()) <= MERGE_CONTENT_BULLET_WORD_LIMIT


def _is_short_lettered_point(text: str) -> bool:
    stripped = str(text or "").strip()
    if not LETTERED_POINT_RE.match(stripped):
        return False
    point_text = _strip_point_marker(stripped)
    return 2 <= _word_count(point_text) <= MERGE_CONTENT_LETTERED_WORD_LIMIT


def _lettered_point_marker(text: str) -> str:
    match = LETTERED_POINT_RE.match(str(text or "").strip())
    return match.group(1).lower() if match else ""


def _lettered_points_are_sequential(previous_entry: dict[str, Any], next_entry: dict[str, Any]) -> bool:
    previous_marker = _lettered_point_marker(str(previous_entry.get("text", "") or ""))
    next_marker = _lettered_point_marker(str(next_entry.get("text", "") or ""))
    if not previous_marker or not next_marker:
        return False
    return ord(next_marker) == ord(previous_marker) + 1


def _is_table_responsibility_cell(text: str) -> bool:
    stripped = str(text or "").strip()
    if not stripped:
        return False
    words = re.findall(r"\b\w+\b", stripped.lower())
    if len(words) > 10:
        return False
    role_tokens = {
        "qa",
        "head",
        "owner",
        "section",
        "investigation",
        "department",
        "approver",
        "reviewer",
        "analyst",
        "supervisor",
        "quality",
    }
    return bool(set(words) & role_tokens) and not any(char in stripped for char in ".;")


def _is_short_procedural_point(text: str) -> bool:
    stripped = str(text or "").strip()
    if not PROCEDURAL_POINT_RE.match(stripped):
        return False
    point_text = _strip_point_marker(stripped)
    if not _starts_with_procedure_action(point_text):
        return False
    return _word_count(point_text) <= MERGE_CONTENT_PROCEDURE_WORD_LIMIT


def _merge_point_section_key(entries: list[dict[str, Any]], index: int, entry: dict[str, Any], text: str) -> str:
    marker = _procedural_point_marker(text)
    if marker:
        parts = marker.split(".")
        if len(parts) > 1:
            return f"procedure:{'.'.join(parts[:-1])}"
        return f"procedure:{marker}"
    section = _section_number_for_entry(entries, index)
    if section:
        return f"section:{section}"
    return f"page:{int(entry.get('page_number', 0) or 0)}"


def _procedural_point_marker(text: str) -> str:
    match = re.match(r"^\s*(\d+(?:\.\d+){1,5})\.?\s+", str(text or "").strip())
    return match.group(1) if match else ""


def _is_short_fragmented_point(text: str) -> bool:
    return _is_short_bullet_line(text) or _is_short_procedural_point(text)


def _merge_run_is_actionable(run: list[dict]) -> bool:
    if not run:
        return False
    if any(PROCEDURAL_POINT_RE.match(str(entry.get("text", "") or "").strip()) for entry in run):
        return len(run) >= MERGE_CONTENT_MIN_PROCEDURE_RUN
    return len(run) >= MERGE_CONTENT_MIN_BULLET_RUN


def _merge_content_kind(run: list[dict]) -> str:
    if any(PROCEDURAL_POINT_RE.match(str(entry.get("text", "") or "").strip()) for entry in run):
        return "combine_fragmented_points"
    return "combine_bullets"


def _inline_lettered_points(text: str) -> list[tuple[str, str]]:
    normalized = str(text or "").strip()
    if not normalized:
        return []
    matches = list(re.finditer(r"(?<![A-Za-z])([a-z])\.\s*", normalized, flags=re.IGNORECASE))
    if len(matches) < MERGE_CONTENT_MIN_LETTERED_RUN:
        return []
    points: list[tuple[str, str]] = []
    for index, match in enumerate(matches):
        marker = match.group(1).lower()
        start = match.end()
        end = matches[index + 1].start() if index + 1 < len(matches) else len(normalized)
        point_text = normalized[start:end].strip(" ;.")
        if point_text:
            points.append((marker, point_text))
    return points


def _inline_lettered_points_suggestion(run: list[tuple[str, str]]) -> str:
    points = [_clean_fragmented_point(point) for _, point in run]
    points = [point for point in points if point]
    if not points:
        return ""
    if len(points) == 1:
        return points[0]
    if len(points) == 2:
        return f"{points[0]}; and {points[1]}."
    return f"{'; '.join(points[:-1])}; and {points[-1]}."


def _strip_point_marker(text: str) -> str:
    stripped = str(text or "").strip()
    stripped = SHORT_BULLET_RE.sub("", stripped)
    stripped = LETTERED_POINT_RE.sub("", stripped)
    stripped = ROMAN_POINT_RE.sub("", stripped)
    stripped = PROCEDURAL_POINT_RE.sub("", stripped)
    return stripped.strip(" .;")


def _combine_bullet_suggestion(run: list[dict]) -> str:
    points = [
        _clean_fragmented_point(_strip_point_marker(str(entry.get("text", "") or "")))
        for entry in run
    ]
    points = [point for point in points if point]
    if not points:
        return ""
    original_text = " ".join(str(entry.get("text", "") or "").strip() for entry in run)
    if any(PROCEDURAL_POINT_RE.match(str(entry.get("text", "") or "").strip()) for entry in run):
        suggestion = _procedural_points_suggestion(points)
        if _word_count(suggestion) <= _word_count(original_text):
            return suggestion
    if len(points) == 1:
        return points[0] if points[0].endswith((".", "?", "!")) else f"{points[0]}."
    if len(points) == 2:
        return f"{points[0].rstrip('.')}; and {points[1].rstrip('.')}."
    # Always keep every point — merge means join, never truncate to a subset.
    return f"{'; '.join(point.rstrip('.') for point in points[:-1])}; and {points[-1].rstrip('.')}."


def _clean_fragmented_point(text: str) -> str:
    suggestion = str(text or "").strip()
    suggestion = re.sub(r"\s+", " ", suggestion)
    suggestion = re.sub(r"\.\s+(?=[A-Z])", " and ", suggestion)
    return suggestion.strip(" .;")

def _procedural_points_suggestion(points: list[str]) -> str:
    if len(points) <= 4:
        return f"{'; '.join(points[:-1])}; and {points[-1]}."
    midpoint = max(2, min(4, len(points) // 2 + len(points) % 2))
    first = "; ".join(points[:midpoint]).rstrip(".")
    second = "; ".join(points[midpoint:]).rstrip(".")
    return f"{first}. {second}."


def _word_count(text: str) -> int:
    return len(re.findall(r"\b\w+\b", str(text or "")))


def _starts_with_procedure_action(text: str) -> bool:
    normalized = re.sub(
        r"^\s*(?:if\s+(?:required|needed),?\s+|again\s+)",
        "",
        str(text or ""),
        flags=re.IGNORECASE,
    )
    return bool(
        re.match(
            r"^\s*(enter|select|click|press|follow|choose|open|close|save|create|change|check|verify|"
            r"record|update|maintain|tick|flag|type|input|provide|confirm)\b",
            normalized,
            re.IGNORECASE,
        )
    )


def _find_section_level_duplication(entries: List[dict]) -> List[Issue]:
    section_entries = _section_candidates(entries)
    if len(section_entries) < 2:
        return []

    section_texts = [_normalize(item["text"]) for item in section_entries]
    pairs = _semantic_duplicate_pairs(section_texts)
    issues: List[Issue] = []
    used_positions: set[int] = set()

    for left_pos, right_pos, score in sorted(pairs, key=lambda pair: pair[2], reverse=True):
        if score < 0.86:
            continue
        if left_pos in used_positions or right_pos in used_positions:
            continue
        used_positions.update({left_pos, right_pos})
        left = section_entries[left_pos]
        right = section_entries[right_pos]
        issues.append(
            _base_issue(
                left["entry"],
                "section_level_duplication",
                left["text"],
                "Consolidate overlapping sections into a single section with one clear purpose statement.",
                similarity=score,
                duplicate_of={
                    "page_number": right["entry"].get("page_number"),
                    "line_number": right["entry"].get("line_number"),
                    "line_end_number": int(right["entry"].get("line_number", 1) or 1) + max(1, int(right["entry"].get("line_count", 1) or 1)) - 1,
                    "paragraph_number": right["entry"].get("paragraph_number"),
                    "text": right["text"],
                },
            )
        )

    return issues


def _find_flow_breaks(entries: List[dict]) -> List[Issue]:
    section_entries = _section_candidates(entries)
    if len(section_entries) < 3:
        return []

    issues: List[Issue] = []
    normalized_sections = [_normalize(item["text"]) for item in section_entries]
    for index in range(1, len(section_entries) - 1):
        previous_text = normalized_sections[index - 1]
        current_text = normalized_sections[index]
        next_text = normalized_sections[index + 1]

        previous_similarity = _lexical_similarity(current_text, previous_text)
        next_similarity = _lexical_similarity(current_text, next_text)
        bounce_similarity = _lexical_similarity(previous_text, next_text)

        if previous_similarity <= 0.22 and next_similarity <= 0.22 and bounce_similarity >= 0.42:
            current = section_entries[index]
            issues.append(
                _base_issue(
                    current["entry"],
                    "flow_breaks",
                    current["text"],
                    "Reorder or tighten this section so the document progresses in one logical topic sequence.",
                    previous_similarity=round(previous_similarity, 3),
                    next_similarity=round(next_similarity, 3),
                    bounce_similarity=round(bounce_similarity, 3),
                )
            )
    return issues


def _find_formatting_issues(entries: List[dict], progress_callback: ProgressCallback | None = None) -> List[Issue]:
    issues: List[Issue] = []
    short_run: list[dict] = []
    blank_run: list[dict] = []

    image_entries = [
        entry
        for entry in entries
        if _is_image_block_entry(entry) and not _is_likely_logo_image(entry)
    ]
    image_total = len(image_entries)
    if image_total and progress_callback:
        progress_callback(
            {
                "phase": "image_analysis_started",
                "message": f"Analysing {image_total} image block{'s' if image_total != 1 else ''}",
                "image_total": image_total,
            }
        )

    issues.extend(_find_image_crop_issues(entries, progress_callback=progress_callback, image_total=image_total))
    issues.extend(_find_sequential_image_layout_issues(entries, progress_callback=progress_callback, image_total=image_total))

    if image_total and progress_callback:
        progress_callback(
            {
                "phase": "image_analysis_complete",
                "message": "Image analysis complete",
                "image_total": image_total,
            }
        )

    issues.extend(detect_line_spacing_issues(entries))
    issues.extend(detect_section_spacing_issues(entries))
    issues.extend(_detect_pdf_bottom_page_space_issues(entries))
    source_spacing_metadata = _has_source_spacing_metadata(entries)

    for index, entry in enumerate(entries):
        text = entry.get("text", "")
        previous_entry = entries[index - 1] if index > 0 else None

        if _is_visual_gap_boundary_entry(entry):
            issues.extend(_short_spacing_issues(short_run))
            short_run = []
            continue

        if _is_table_like_entry(entry):
            previous_entry = entries[index - len(blank_run) - 1] if blank_run and index - len(blank_run) - 1 >= 0 else None
            issues.extend(_blank_spacing_issues(blank_run, previous_entry=previous_entry, next_entry=entry))
            issues.extend(_short_spacing_issues(short_run))
            blank_run = []
            short_run = []
            continue

        if entry.get("has_manual_page_break"):
            manual_break_evidence = _manual_page_break_evidence(entries, index)
            if not manual_break_evidence:
                continue
            if _is_spacing_exempt_entry(entry) or _is_spacing_exempt_text(manual_break_evidence):
                continue
            issues.append(
                _base_issue(
                    entry,
                    "formatting_inefficiency",
                    manual_break_evidence,
                    "Remove manual page breaks unless they are required by the final publishing format.",
                    issue_name="Manual page break creates extra spacing",
                    severity="Medium",
                    spacing_issue_kind="manual_page_break",
                    evidence_text=manual_break_evidence,
                    optimization_score=18,
                )
            )

        estimated_blank_lines = 0 if source_spacing_metadata else _estimated_vertical_blank_lines(entry)
        if (
            estimated_blank_lines > 0
            and not _should_ignore_spacing_gap(previous_entry, entry)
            and not _is_spacing_exempt_entry(entry)
            and not _is_spacing_exempt_entry(previous_entry)
        ):
            anchor_entry = previous_entry if previous_entry is not None else entry
            evidence = _spacing_evidence_before_gap(
                previous_entry,
                gap_length=f"{estimated_blank_lines} blank line{'s' if estimated_blank_lines != 1 else ''}",
            )
            issues.append(
                _base_issue(
                    anchor_entry,
                    "formatting_inefficiency",
                    evidence or str(anchor_entry.get("text", "") or "").strip(),
                    "Reduce extra vertical spacing before this paragraph or section unless the publishing format explicitly requires it.",
                    issue_name="Excessive spacing between content blocks",
                    severity="High",
                    spacing_issue_kind="blank_gaps",
                    spacing_source="paragraph geometry",
                    blank_paragraph_count=estimated_blank_lines,
                    vertical_gap_points=round(float(entry.get("gap_before", 0.0) or 0.0), 2),
                    evidence_text=evidence,
                    next_context=str(entry.get("text", "") or "").strip(),
                    optimization_score=30 if estimated_blank_lines >= 3 else 20,
                )
            )

        if entry.get("is_blank_paragraph"):
            blank_run.append(entry)
            issues.extend(_short_spacing_issues(short_run))
            short_run = []
            continue
        previous_entry = entries[index - len(blank_run) - 1] if blank_run and index - len(blank_run) - 1 >= 0 else None
        if not source_spacing_metadata:
            issues.extend(_blank_spacing_issues(blank_run, previous_entry=previous_entry, next_entry=entry))
        blank_run = []

        word_count = len(text.split())
        if _is_short_spacing_candidate(entry, word_count):
            short_run.append(entry)
        else:
            issues.extend(_short_spacing_issues(short_run))
            short_run = []

    previous_entry = entries[len(entries) - len(blank_run) - 1] if blank_run and len(entries) - len(blank_run) - 1 >= 0 else None
    if not source_spacing_metadata:
        issues.extend(_blank_spacing_issues(blank_run, previous_entry=previous_entry, next_entry=None))
    issues.extend(_short_spacing_issues(short_run))
    return issues


def _find_sequential_image_layout_issues(
    entries: List[dict],
    progress_callback: ProgressCallback | None = None,
    image_total: int = 0,
) -> List[Issue]:
    issues: List[Issue] = []
    image_entries = [
        (index, entry)
        for index, entry in enumerate(entries)
        if _is_image_block_entry(entry) and not _is_likely_logo_image(entry)
    ]
    if image_entries and progress_callback:
        progress_callback(
            {
                "phase": "image_layout_analysis",
                "message": "Checking related images for side-by-side layout",
                "image_total": image_total or len(image_entries),
            }
        )
    used_indexes: set[int] = set()

    for position, (index, entry) in enumerate(image_entries):
        if index in used_indexes:
            continue
        group = [(index, entry)]
        for next_position in range(position + 1, len(image_entries)):
            if len(group) >= 3:
                break
            next_index, next_entry = image_entries[next_position]
            if next_index in used_indexes:
                continue
            if not _image_entries_are_related(entries, group[-1][0], group[-1][1], next_index, next_entry):
                break
            group.append((next_index, next_entry))
        if len(group) < 2:
            continue

        used_indexes.update(item[0] for item in group)
        first_entry = group[0][1]
        section_number = _section_number_for_entry(entries, group[0][0])
        source_positions = [
            {
                "page_number": int(image_entry.get("page_number", 0) or 0),
                "paragraph_number": int(image_entry.get("paragraph_number", 0) or 0),
                "line_number": int(image_entry.get("line_number", 0) or 0),
                "image_order": int(image_entry.get("image_order", 0) or 0),
            }
            for _, image_entry in group
        ]
        evidence_images = [
            {
                "path": str(image_entry.get("image_path", "") or ""),
                "caption": str(image_entry.get("image_caption", "") or f"Image {image_entry.get('image_order', 0) or 0}"),
                "width": float(image_entry.get("image_width", 0.0) or 0.0),
                "height": float(image_entry.get("image_height", 0.0) or 0.0),
                "page_number": int(image_entry.get("page_number", 0) or 0),
                "paragraph_number": int(image_entry.get("paragraph_number", 0) or 0),
            }
            for _, image_entry in group
            if str(image_entry.get("image_path", "") or "").strip()
        ]
        # Performance: building composite solution images requires reading/cropping images (expensive).
        # Default to deferring composites until the user reviews/applies the suggestion.
        solution_images = []
        if BUILD_IMAGE_LAYOUT_SOLUTIONS and len(evidence_images) >= 2:
            first_path = str(evidence_images[0].get("path", "") or "").strip()
            if first_path:
                merge_evidence_images = evidence_images[:3]
                first_parent = Path(first_path).resolve().parent
                solution_path = first_parent / (
                    f"side-by-side-p{int(first_entry.get('page_number', 0) or 0)}"
                    f"-para{int(first_entry.get('paragraph_number', 0) or 0)}.png"
                )
                built = build_side_by_side_solution(
                    [cropped_image_path_for_merge(image.get("path", "")) for image in merge_evidence_images],
                    solution_path,
                    max_images=min(3, len(merge_evidence_images)),
                    crop_inputs=False,
                )
                if built:
                    built["caption"] = "Cropped side-by-side solution"
                    built["image_count"] = min(3, len(merge_evidence_images))
                    solution_images.append(built)
        confidence_score = round(min(0.95, 0.55 + (0.1 * len(group)) + _image_group_confidence_bonus(entries, group)), 2)
        issues.append(
            _base_issue(
                first_entry,
                "image_detection",
                " / ".join(str(item[1].get("text", "") or "[Image]").strip() for item in group),
                "Place these related images side by side in a two-column layout if the image text remains readable and the reading order is unchanged.",
                issue_name="Side by Side Images",
                severity="High",
                image_issue_kind="side_by_side",
                image_issue_kind_label="Side-by-side image layout",
                category_description="Related screenshots are stacked vertically but can be placed side by side",
                section_number=section_number,
                source_image_positions=source_positions,
                reason="These related images are stacked vertically in the same section even though their size and proximity suggest that a side-by-side layout would reduce vertical space and keep the explanation together.",
                recommendation="Place the related screenshots side by side with aligned captions or step labels, keeping the current order only if compliance or safety does not require a top-to-bottom sequence.",
                suggested_layout="Two-column image layout with captions preserved beneath each image.",
                confidence_score=confidence_score,
                evidence_images=evidence_images,
                solution_images=solution_images,
            )
        )

    return issues


def _find_image_crop_issues(
    entries: List[dict],
    progress_callback: ProgressCallback | None = None,
    image_total: int = 0,
) -> List[Issue]:
    issues: List[Issue] = []
    used_paths: set[str] = set()
    processed_images = 0
    for entry in entries:
        if not _is_image_block_entry(entry) or _is_likely_logo_image(entry):
            continue
        image_path = str(entry.get("image_path", "") or "").strip()
        if not image_path or image_path in used_paths:
            continue
        used_paths.add(image_path)
        processed_images += 1
        if progress_callback:
            progress_callback(
                {
                    "phase": "image_crop_analysis",
                    "message": f"Checking image {processed_images} of {image_total or '?'} for blank workspace",
                    "image_current": processed_images,
                    "image_total": image_total or 0,
                    "page_number": int(entry.get("page_number", 0) or 0),
                    "image_order": int(entry.get("image_order", 0) or 0),
                }
            )
        width = float(entry.get("image_width", 0.0) or 0.0)
        height = float(entry.get("image_height", 0.0) or 0.0)
        if not _image_has_crop_candidate_size(entry, image_path):
            continue
        evidence_images = [
            {
                "path": image_path,
                "caption": str(entry.get("image_caption", "") or "Evidence image"),
                "width": width,
                "height": height,
                "page_number": int(entry.get("page_number", 0) or 0),
                "paragraph_number": int(entry.get("paragraph_number", 0) or 0),
            }
        ]
        if is_likely_flowchart_or_diagram(image_path):
            cropped = detect_blank_workspace_solution_with_fallback(image_path, allow_diagram=True)
            if cropped:
                removed_fraction = float(cropped.get("removed_fraction", 0.0) or 0.0)
                issues.append(
                    _base_issue(
                        entry,
                        "image_detection",
                        str(entry.get("text", "") or "[Image]").strip(),
                        "Replace this diagram screenshot with the safely cropped solution image so blank right/bottom workspace is removed while preserving every step, connector, and label.",
                        issue_name="Image Crop",
                        severity="High",
                        image_issue_kind="crop",
                        image_issue_kind_label="Crop blank diagram workspace",
                        category_description="Diagram screenshots contain removable blank right-side or bottom-side workspace",
                        reason="This image appears to be a flowchart or process diagram with removable blank workspace. The crop keeps the full diagram content and removes only empty right/bottom space.",
                        recommendation="Use the cropped solution image shown here as the replacement and verify all boxes, arrows, and labels remain visible.",
                        removed_fraction=removed_fraction,
                        crop_right=int(cropped.get("crop_right", 0) or 0),
                        crop_bottom=int(cropped.get("crop_bottom", 0) or 0),
                        evidence_images=evidence_images,
                        solution_images=[cropped],
                        confidence_score=round(min(0.98, 0.62 + removed_fraction), 2),
                    )
                )
                continue
            continue
        cropped = detect_blank_workspace_solution_with_fallback(image_path)
        if not cropped:
            continue
        removed_fraction = float(cropped.get("removed_fraction", 0.0) or 0.0)
        solution_images = [cropped]
        issues.append(
            _base_issue(
                entry,
                "image_detection",
                str(entry.get("text", "") or "[Image]").strip(),
                "Replace this screenshot with the cropped solution image so blank right/bottom workspace is removed before embedding.",
                issue_name="Image Crop",
                severity="High",
                image_issue_kind="crop",
                image_issue_kind_label="Crop blank screenshot workspace",
                category_description="Screenshots contain removable blank right-side or bottom-side workspace",
                reason="The extracted screenshot contains trimmable blank right or bottom workspace that uses page space without adding information.",
                recommendation="Use the cropped solution image shown here as the replacement so the same visual evidence takes less space.",
                removed_fraction=removed_fraction,
                crop_right=int(cropped.get("crop_right", 0) or 0),
                crop_bottom=int(cropped.get("crop_bottom", 0) or 0),
                evidence_images=evidence_images,
                solution_images=solution_images,
                confidence_score=round(min(0.98, 0.62 + removed_fraction), 2),
            )
        )
    return issues


def _image_has_crop_candidate_size(entry: dict[str, Any], image_path: str) -> bool:
    width = float(entry.get("image_width", 0.0) or 0.0)
    height = float(entry.get("image_height", 0.0) or 0.0)
    if width > 120 and height > 120:
        return True

    pixel_size = _image_pixel_size(image_path)
    if pixel_size is None:
        return False
    pixel_width, pixel_height = pixel_size

    return pixel_width > 120 and pixel_height > 120


def _image_pixel_size(image_path: str) -> tuple[int, int] | None:
    try:
        from PIL import Image

        with Image.open(image_path) as image:
            return image.size
    except Exception:
        return None


def detect_line_spacing_issues(entries: List[dict]) -> List[Issue]:
    settings = _project_settings()
    if any(str(entry.get("source_format", "")).lower() == "docx" for entry in entries):
        return _detect_docx_line_spacing_issues(entries, settings)
    if any(str(entry.get("source_format", "")).lower() == "pdf" for entry in entries):
        return _detect_pdf_line_spacing_issues(entries, settings)

    issues: List[Issue] = []
    for entry in entries:
        if entry.get("is_blank_paragraph") or _is_table_like_entry(entry):
            continue
        text = str(entry.get("text", "") or "")
        if "\n" not in text:
            continue
        blank_runs = _internal_blank_line_runs(text)
        for blank_line_count, snippet in blank_runs:
            issues.append(
                _base_issue(
                    entry,
                    "formatting_inefficiency",
                    snippet or text.strip() or "[blank line pattern]",
                    "Reduce repeated blank lines and keep no more than one empty line between content blocks unless the final format requires it.",
                    issue_name="Extra blank lines detected",
                    severity="High",
                    blank_paragraph_count=blank_line_count,
                    repeated_newline_pattern=True,
                    optimization_score=28 if blank_line_count >= 3 else 20,
                )
            )
    return issues


def detect_section_spacing_issues(entries: List[dict]) -> List[Issue]:
    settings = _project_settings()
    if any(str(entry.get("source_format", "")).lower() == "docx" for entry in entries):
        return _detect_docx_blank_gap_issues(entries, settings)
    if any(str(entry.get("source_format", "")).lower() == "pdf" for entry in entries):
        return _detect_pdf_blank_gap_issues(entries, settings)

    issues: List[Issue] = []
    for index, entry in enumerate(entries):
        if not entry.get("is_blank_paragraph"):
            continue

        run_end = index
        while run_end + 1 < len(entries) and entries[run_end + 1].get("is_blank_paragraph"):
            run_end += 1
        if run_end != index:
            # Only evaluate the first item in each blank run.
            if entries[index - 1].get("is_blank_paragraph") if index > 0 else False:
                continue

        blank_count = run_end - index + 1
        previous_entry = entries[index - 1] if index > 0 else None
        next_entry = entries[run_end + 1] if run_end + 1 < len(entries) else None
        if previous_entry is None or next_entry is None:
            continue
        if _is_table_spacing_boundary(previous_entry, next_entry):
            continue
        if _should_ignore_spacing_gap(previous_entry, next_entry):
            continue

        previous_is_heading = _is_heading(previous_entry)
        next_is_heading = _is_heading(next_entry)
        if previous_is_heading and blank_count >= 2:
            issues.append(
                _base_issue(
                    previous_entry,
                    "formatting_inefficiency",
                    previous_entry.get("text", "") or "[Heading spacing]",
                    "Reduce blank lines immediately after this heading so the section starts more tightly.",
                    issue_name="Unnecessary blank space after heading",
                    severity="High",
                    blank_paragraph_count=blank_count,
                    optimization_score=26 if blank_count >= 3 else 18,
                )
            )
        if next_is_heading and blank_count >= 2:
            evidence = _spacing_evidence_before_gap(
                previous_entry,
                gap_length=f"{blank_count} blank lines",
            )
            issues.append(
                _base_issue(
                    previous_entry,
                    "formatting_inefficiency",
                    evidence or str(previous_entry.get("text", "") or "").strip(),
                    "Reduce blank lines before this heading so sections remain visually connected without excess vertical space.",
                    issue_name="Unnecessary blank space before section",
                    severity="High",
                    spacing_issue_kind="blank_gaps",
                    blank_paragraph_count=blank_count,
                    evidence_text=evidence,
                    next_context=str(next_entry.get("text", "") or "").strip(),
                    optimization_score=26 if blank_count >= 3 else 18,
                )
            )
        if previous_is_heading is False and next_is_heading is False and blank_count >= 2:
            evidence = _spacing_evidence_before_gap(
                previous_entry,
                gap_length=f"{blank_count} blank lines",
            )
            issues.append(
                _base_issue(
                    previous_entry,
                    "formatting_inefficiency",
                    evidence or str(previous_entry.get("text", "") or "").strip(),
                    "Reduce blank lines between these paragraphs or merge the spacing into the surrounding paragraph style.",
                    issue_name="Excessive spacing between content blocks",
                    severity="High",
                    spacing_issue_kind="blank_gaps",
                    blank_paragraph_count=blank_count,
                    evidence_text=evidence,
                    next_context=str(next_entry.get("text", "") or "").strip(),
                    optimization_score=24 if blank_count >= 3 else 16,
                )
            )
    return issues


def _detect_docx_line_spacing_issues(entries: list[dict], settings: dict[str, Any]) -> list[Issue]:
    threshold = float(settings["line_spacing"])
    affected: list[dict[str, Any]] = []
    for entry in entries:
        if str(entry.get("source_format", "")).lower() != "docx":
            continue
        if entry.get("is_blank_paragraph") or _is_visual_gap_boundary_entry(entry):
            continue
        text = str(entry.get("text", "") or "").strip()
        if not text or _line_is_ignored(text, settings) or _is_spacing_exempt_entry(entry):
            continue
        reasons = _docx_line_spacing_reasons(entry, threshold)
        if reasons:
            affected.append({"entry": entry, "reasons": reasons})

    if len(affected) < 2:
        return []

    max_value = max(float(reason["value"]) for item in affected for reason in item["reasons"])
    sample_text = " / ".join(str(item["entry"].get("text", "") or "").strip() for item in affected[:3])
    first = affected[0]["entry"]
    return [
        _base_issue(
            first,
            "formatting_inefficiency",
            sample_text,
            "Reduce paragraph line spacing or before/after spacing so normal text uses a compact layout.",
            issue_name="Line spacing can be reduced",
            severity="High",
            spacing_issue_kind="line_spacing",
            spacing_source="DOCX paragraph structure",
            affected_paragraph_count=len(affected),
            measured_values=[item["reasons"] for item in affected[:8]],
            allowed_threshold=threshold,
            max_measured_value=round(max_value, 2),
            evidence_text=sample_text,
            optimization_score=28,
        )
    ]


def _docx_line_spacing_reasons(entry: dict[str, Any], threshold: float) -> list[dict[str, Any]]:
    rule = str(entry.get("line_spacing_rule", "") or "").upper()
    multiple = float(entry.get("line_spacing", 0.0) or 0.0)
    line_spacing_pt = float(entry.get("line_spacing_pt", 0.0) or 0.0)
    space_before = float(entry.get("space_before", 0.0) or 0.0)
    space_after = float(entry.get("space_after", 0.0) or 0.0)
    reasons: list[dict[str, Any]] = []

    if "DOUBLE" in rule:
        reasons.append({"metric": "line_spacing_rule", "value": 2.0, "label": rule})
    elif "ONE_POINT_FIVE" in rule or "1.5" in rule:
        reasons.append({"metric": "line_spacing_rule", "value": 1.5, "label": rule})
    elif "MULTIPLE" in rule and multiple > 1.15:
        reasons.append({"metric": "line_spacing_multiple", "value": round(multiple, 3), "label": rule})
    elif ("EXACT" in rule or "AT_LEAST" in rule) and line_spacing_pt > 14.25:
        reasons.append({"metric": "line_spacing_pt", "value": round(line_spacing_pt, 2), "label": rule})
    elif multiple > 1.15:
        reasons.append({"metric": "line_spacing_multiple", "value": round(multiple, 3), "label": rule or "MULTIPLE"})

    if space_before > threshold:
        reasons.append({"metric": "space_before", "value": round(space_before, 2), "label": "Space Before"})
    if space_after > threshold:
        reasons.append({"metric": "space_after", "value": round(space_after, 2), "label": "Space After"})
    return reasons


def _detect_docx_blank_gap_issues(entries: list[dict], settings: dict[str, Any]) -> list[Issue]:
    threshold = float(settings["section_spacing"])
    issues: list[Issue] = []
    index = 0
    while index < len(entries):
        entry = entries[index]
        if not entry.get("is_blank_paragraph"):
            index += 1
            continue

        start = index
        while index + 1 < len(entries) and entries[index + 1].get("is_blank_paragraph"):
            index += 1
        end = index
        previous_entry = _nearest_real_text_entry(entries, start, -1)
        next_entry = _nearest_real_text_entry(entries, end, 1)
        between = entries[(entries.index(previous_entry) + 1 if previous_entry in entries else start) : (entries.index(next_entry) if next_entry in entries else end + 1)]
        if previous_entry is None or next_entry is None or any(_is_visual_gap_boundary_entry(item) for item in between):
            index += 1
            continue
        if _is_spacing_exempt_entry(previous_entry) or _is_spacing_exempt_entry(next_entry):
            index += 1
            continue

        blank_entries = entries[start : end + 1]
        estimated = (
            float(previous_entry.get("space_after", 0.0) or 0.0)
            + sum(float(blank.get("space_before", 0.0) or 0.0) + float(blank.get("space_after", 0.0) or 0.0) + _blank_paragraph_fallback_height(blank) for blank in blank_entries)
            + float(next_entry.get("space_before", 0.0) or 0.0)
        )
        if estimated >= threshold or len(blank_entries) >= 2:
            evidence = _spacing_evidence_before_gap(
                previous_entry,
                gap_length=f"{estimated:.1f} pt",
            )
            issues.append(
                _base_issue(
                    previous_entry,
                    "formatting_inefficiency",
                    evidence or str(previous_entry.get("text", "") or "").strip(),
                    "Reduce consecutive blank paragraphs or paragraph spacing between these text blocks.",
                    issue_name="Excessive spacing between content blocks",
                    severity="High",
                    spacing_issue_kind="blank_gaps",
                    spacing_source="DOCX paragraph structure",
                    gap_count=1,
                    blank_paragraph_count=len(blank_entries),
                    estimated_gap_points=round(estimated, 2),
                    allowed_threshold=threshold,
                    evidence_text=evidence,
                    next_context=str(next_entry.get("text", "") or "").strip(),
                    optimization_score=28,
                )
            )
        index += 1
    return issues


def _detect_pdf_line_spacing_issues(entries: list[dict], settings: dict[str, Any]) -> list[Issue]:
    # PDF extraction splits tables, lists, and wrapped paragraphs into visual lines.
    # Per-line spacing creates false positives in those areas, so PDFs use only
    # section-level blank-gap detection below.
    return []


def _detect_pdf_blank_gap_issues(entries: list[dict], settings: dict[str, Any]) -> list[Issue]:
    section_blocks = [
        entry for entry in entries
        if _is_pdf_section_spacing_candidate(entry)
    ]
    section_blocks.sort(key=_pdf_entry_sort_key)
    content_blocks = [
        entry for entry in entries
        if _is_pdf_line_spacing_content_candidate(entry) or _is_pdf_section_spacing_candidate(entry)
    ]
    content_blocks.sort(key=_pdf_entry_sort_key)
    issues: list[Issue] = []
    seen_pairs: set[tuple[int, int, int, int]] = set()
    for upper, lower in list(zip(section_blocks, section_blocks[1:])) + list(zip(content_blocks, content_blocks[1:])):
        if int(upper.get("page_number", 0) or 0) != int(lower.get("page_number", 0) or 0):
            continue
        if not _pdf_entries_are_vertical_same_column(upper, lower):
            continue
        section_gap_pair = _pdf_section_gap_pair(upper, lower)
        context_marker = ""
        if not section_gap_pair:
            context_marker = _pdf_prior_section_marker_for_gap(content_blocks, upper, lower)
        if not section_gap_pair and not context_marker:
            continue
        pair_key = (
            int(upper.get("page_number", 0) or 0),
            int(upper.get("line_number", 0) or 0),
            int(lower.get("page_number", 0) or 0),
            int(lower.get("line_number", 0) or 0),
        )
        if pair_key in seen_pairs:
            continue
        seen_pairs.add(pair_key)
        gap = float(lower.get("top", 0.0) or 0.0) - float(upper.get("bottom", 0.0) or 0.0)
        reference_height = max(
            float(upper.get("line_height", 0.0) or 0.0),
            float(upper.get("font_size", 0.0) or 0.0),
            float(lower.get("line_height", 0.0) or 0.0),
            float(lower.get("font_size", 0.0) or 0.0),
            10.0,
        )
        threshold = _pdf_section_gap_threshold(upper, lower, reference_height, context_marker=context_marker)
        if gap <= threshold:
            continue
        evidence = _spacing_evidence_before_gap(
            upper,
            gap_length=f"{gap:.1f} pt",
        ) or str(upper.get("text", "") or "").strip()
        issues.append(
            _base_issue(
                upper,
                "formatting_inefficiency",
                evidence,
                "Reduce the extra vertical gap between these adjacent document blocks or sections so the section flow remains compact.",
                issue_name="Excessive spacing between document blocks",
                severity="High",
                spacing_issue_kind="section_block_gap",
                spacing_source="PDF block geometry",
                section_transition_gap=True,
                upper_section_marker=_numbered_outline_marker(str(upper.get("text", "") or "")) or context_marker,
                lower_section_marker=_numbered_outline_marker(str(lower.get("text", "") or "")),
                measured_gap_points=round(gap, 2),
                allowed_threshold=round(threshold, 2),
                evidence_text=evidence,
                next_context=str(lower.get("text", "") or "").strip(),
                optimization_score=34,
            )
        )
    return issues


def _pdf_entry_sort_key(entry: dict[str, Any]) -> tuple[int, float, float]:
    return (
        int(entry.get("page_number", 0) or 0),
        float(entry.get("top", 0.0) or 0.0),
        float(entry.get("x0", 0.0) or 0.0),
    )


def _pdf_prior_section_marker_for_gap(
    entries: list[dict[str, Any]],
    upper: dict[str, Any],
    lower: dict[str, Any],
) -> str:
    lower_marker = _numbered_outline_marker(str(lower.get("text", "") or ""))
    if not lower_marker or not _pdf_numbered_heading_text(lower):
        return ""
    lower_parts = lower_marker.split(".")
    if len(lower_parts) > 2:
        return ""
    page_number = int(upper.get("page_number", 0) or 0)
    upper_top = float(upper.get("top", 0.0) or 0.0)
    upper_x0 = float(upper.get("x0", 0.0) or 0.0)
    candidates = [
        entry for entry in entries
        if int(entry.get("page_number", 0) or 0) == page_number
        and float(entry.get("top", 0.0) or 0.0) <= upper_top
        and abs(float(entry.get("x0", 0.0) or 0.0) - upper_x0) <= 48.0
        and _numbered_outline_marker(str(entry.get("text", "") or ""))
    ]
    if not candidates:
        return ""
    previous = max(candidates, key=lambda entry: float(entry.get("top", 0.0) or 0.0))
    marker = _numbered_outline_marker(str(previous.get("text", "") or ""))
    if not marker:
        return ""
    marker_parts = marker.split(".")
    if marker_parts[0] == lower_parts[0]:
        return ""
    return marker if len(marker_parts) >= 2 else ""


def _detect_pdf_bottom_page_space_issues(entries: list[dict]) -> list[Issue]:
    pages: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for entry in entries:
        if str(entry.get("source_format", "")).lower() != "pdf":
            continue
        page_number = int(entry.get("page_number", 0) or 0)
        if page_number <= 1:
            continue
        if not str(entry.get("text", "") or "").strip() and not _is_image_block_entry(entry):
            continue
        pages[page_number].append(entry)

    issues: list[Issue] = []
    for page_number, page_entries in sorted(pages.items()):
        page_height = max(float(entry.get("page_height", 0.0) or 0.0) for entry in page_entries)
        if page_height <= 0:
            continue
        footer_top = _pdf_footer_boundary_top(page_entries, page_height)
        content_entries = [
            entry for entry in page_entries
            if _is_pdf_bottom_space_content_entry(entry, footer_top)
        ]
        if not content_entries:
            continue
        last_content = max(content_entries, key=lambda entry: float(entry.get("bottom", 0.0) or 0.0))
        content_bottom = float(last_content.get("bottom", 0.0) or 0.0)
        unused_space = footer_top - content_bottom
        threshold = max(MIN_PDF_BOTTOM_SPACE_POINTS, page_height * 0.28)
        if unused_space < threshold:
            continue
        evidence = _spacing_evidence_before_gap(
            last_content,
            gap_length=f"{unused_space:.1f} pt",
        ) or str(last_content.get("text", "") or "").strip()
        issues.append(
            _base_issue(
                last_content,
                "formatting_inefficiency",
                evidence or "Large unused area at the bottom of this page",
                "Reduce the unused bottom-page space by moving following content up or resizing nearby content when the document format allows it.",
                issue_name="Unused bottom page space",
                severity="High",
                spacing_issue_kind="bottom_page_space",
                spacing_source="PDF page geometry",
                measured_gap_points=round(unused_space, 2),
                allowed_threshold=round(threshold, 2),
                evidence_text=evidence,
                optimization_score=18,
            )
        )
    return issues


def _pdf_footer_boundary_top(page_entries: list[dict[str, Any]], page_height: float) -> float:
    footer_candidates: list[float] = []
    lower_page_start = page_height * 0.58
    for entry in page_entries:
        top = float(entry.get("top", 0.0) or 0.0)
        text = str(entry.get("text", "") or "").strip()
        if top < lower_page_start:
            continue
        if _is_pdf_footer_or_metadata_entry(entry) or _is_document_metadata_text(text):
            footer_candidates.append(top)
    if footer_candidates:
        return min(footer_candidates)
    return page_height - 72.0


def _is_pdf_bottom_space_content_entry(entry: dict[str, Any], footer_top: float) -> bool:
    if float(entry.get("top", 0.0) or 0.0) >= footer_top:
        return False
    if _is_pdf_footer_or_metadata_entry(entry):
        return False
    if _is_image_block_entry(entry):
        return not _is_likely_logo_image(entry)
    text = str(entry.get("text", "") or "").strip()
    if not text or _is_document_metadata_text(text):
        return False
    if _is_pdf_layout_fragment(entry):
        return False
    if _is_pdf_table_row_text(text):
        return False
    if _is_spacing_exempt_text(text) and len(text.split()) <= 10:
        return False
    return True


def _is_pdf_footer_or_metadata_entry(entry: dict[str, Any] | None) -> bool:
    if not entry:
        return False
    text = re.sub(r"\s+", " ", str(entry.get("text", "") or "").strip())
    if not text:
        return False
    top = float(entry.get("top", 0.0) or 0.0)
    page_height = float(entry.get("page_height", 0.0) or 0.0)
    lower_page = page_height > 0 and top >= page_height * 0.55
    footer_text = bool(
        re.search(r"\bpage\s+\d+\s+of\s+\d+\b", text, re.IGNORECASE)
        or re.search(r"\b(?:facility|department|sub\s+department|confidential\s+work\s+product|reference\s+copy)\b", text, re.IGNORECASE)
        or re.search(r"this\s+document\s+has\s+been\s+electronically\s+signed", text, re.IGNORECASE)
        or re.search(r"exported\s+by", text, re.IGNORECASE)
    )
    return footer_text and lower_page


def _pdf_visual_lines(entries: list[dict], settings: dict[str, Any]) -> list[dict[str, Any]]:
    lines: list[dict[str, Any]] = []
    for entry in entries:
        if str(entry.get("source_format", "")).lower() != "pdf" or _is_visual_gap_boundary_entry(entry):
            continue
        raw_lines = entry.get("pdf_lines") or []
        if not raw_lines:
            raw_lines = [
                {
                    "text": line,
                    "top": float(entry.get("top", 0.0) or 0.0) + (offset * max(float(entry.get("line_height", 0.0) or 0.0), 1.0)),
                    "bottom": float(entry.get("top", 0.0) or 0.0) + ((offset + 1) * max(float(entry.get("line_height", 0.0) or 0.0), 1.0)),
                    "x0": float(entry.get("x0", 0.0) or 0.0),
                    "x1": float(entry.get("x1", 0.0) or 0.0),
                    "font_size": float(entry.get("font_size", 0.0) or 0.0),
                }
                for offset, line in enumerate(entry.get("lines") or [entry.get("text", "")])
            ]
        for line in raw_lines:
            text = str(line.get("text", "") or "").strip()
            if not text or _line_is_ignored(text, settings):
                continue
            if _is_spacing_exempt_text(text) or _is_spacing_exempt_entry(entry):
                continue
            top = float(line.get("top", 0.0) or 0.0)
            bottom = float(line.get("bottom", top) or top)
            lines.append(
                {
                    "entry": entry,
                    "page_number": int(entry.get("page_number", 0) or 0),
                    "text": text,
                    "top": top,
                    "bottom": bottom,
                    "x0": float(line.get("x0", 0.0) or 0.0),
                    "x1": float(line.get("x1", 0.0) or 0.0),
                    "height": max(0.0, bottom - top),
                    "font_size": float(line.get("font_size", 0.0) or 0.0),
                }
            )
    lines.sort(key=lambda item: (item["page_number"], item["top"], item["x0"]))
    return lines


def _pdf_lines_are_related(upper: dict[str, Any], lower: dict[str, Any]) -> bool:
    upper_top = float(upper.get("top", 0.0) or 0.0)
    upper_bottom = float(upper.get("bottom", upper_top) or upper_top)
    lower_top = float(lower.get("top", 0.0) or 0.0)
    lower_bottom = float(lower.get("bottom", lower_top) or lower_top)
    if lower_top <= upper_bottom:
        return False
    if upper_bottom > lower_top or lower_bottom < upper_top:
        return False
    upper_x0, upper_x1 = float(upper["x0"]), float(upper["x1"])
    lower_x0, lower_x1 = float(lower["x0"]), float(lower["x1"])
    if upper_x1 <= upper_x0 or lower_x1 <= lower_x0:
        return False
    overlap = max(0.0, min(upper_x1, lower_x1) - max(upper_x0, lower_x0))
    min_width = max(1.0, min(upper_x1 - upper_x0, lower_x1 - lower_x0))
    left_delta = abs(upper_x0 - lower_x0)
    same_column = overlap / min_width >= 0.55 and left_delta <= 36.0
    return same_column


def _pdf_entries_are_vertical_same_column(upper: dict[str, Any], lower: dict[str, Any]) -> bool:
    upper_top = float(upper.get("top", 0.0) or 0.0)
    upper_bottom = float(upper.get("bottom", upper_top) or upper_top)
    lower_top = float(lower.get("top", 0.0) or 0.0)
    if lower_top <= upper_bottom:
        return False
    upper_x0 = float(upper.get("x0", 0.0) or 0.0)
    upper_x1 = float(upper.get("x1", 0.0) or 0.0)
    lower_x0 = float(lower.get("x0", 0.0) or 0.0)
    lower_x1 = float(lower.get("x1", 0.0) or 0.0)
    if upper_x1 <= upper_x0 or lower_x1 <= lower_x0:
        return False
    overlap = max(0.0, min(upper_x1, lower_x1) - max(upper_x0, lower_x0))
    min_width = max(1.0, min(upper_x1 - upper_x0, lower_x1 - lower_x0))
    left_delta = abs(upper_x0 - lower_x0)
    return overlap / min_width >= 0.55 and left_delta <= 36.0


def _pdf_image_between(upper: dict[str, Any], lower: dict[str, Any], images: list[dict]) -> bool:
    upper_bottom = float(upper.get("bottom", 0.0) or 0.0)
    lower_top = float(lower.get("top", 0.0) or 0.0)
    page_number = int(upper.get("page_number", 0) or 0)
    for image in images:
        if int(image.get("page_number", 0) or 0) != page_number:
            continue
        top = float(image.get("top", 0.0) or 0.0)
        bottom = float(image.get("bottom", 0.0) or 0.0)
        if top >= upper_bottom and bottom <= lower_top:
            return True
    return False


def _spacing_evidence_before_gap(
    previous_entry: dict[str, Any] | None,
    next_entry: dict[str, Any] | None = None,
    *,
    gap_length: str = "",
) -> str:
    previous_text = str((previous_entry or {}).get("text", "") or "").strip()
    before = _last_sentence(previous_text) if previous_text and not _is_document_metadata_text(previous_text) else ""
    context_type = _spacing_gap_context_type(previous_entry)
    gap_suffix = f" [Gap: {gap_length}]" if gap_length else ""
    if before:
        return f"{context_type}: {before}{gap_suffix}"
    if context_type != "Sentence":
        return f"{context_type}{gap_suffix}"
    return ""


def _spacing_gap_context_type(entry: dict[str, Any] | None) -> str:
    if _is_image_block_entry(entry):
        return "Image"
    if entry and _is_table_like_entry(entry):
        return "Table"
    return "Sentence"


def _last_sentence(text: str) -> str:
    normalized = re.sub(r"\s+", " ", str(text or "").strip())
    if not normalized:
        return ""
    parts = [part.strip() for part in re.split(r"(?<=[.!?])\s+", normalized) if part.strip()]
    return parts[-1] if parts else normalized


def _nearest_real_text_entry(entries: list[dict], start: int, step: int) -> dict[str, Any] | None:
    index = start + step
    while 0 <= index < len(entries):
        entry = entries[index]
        text = str(entry.get("text", "") or "").strip()
        if (
            text
            and not entry.get("is_blank_paragraph")
            and not entry.get("has_manual_page_break")
            and not _is_visual_gap_boundary_entry(entry)
            and not _is_document_metadata_text(text)
        ):
            return entry
        index += step
    return None


def _blank_paragraph_fallback_height(entry: dict[str, Any]) -> float:
    return max(float(entry.get("line_spacing_pt", 0.0) or 0.0), float(entry.get("line_height", 0.0) or 0.0), 12.0)


def _line_is_ignored(text: str, settings: dict[str, Any]) -> bool:
    stripped = str(text or "").strip()
    return _is_document_metadata_text(stripped) or any(stripped.startswith(prefix) for prefix in settings.get("ignore_lines_startswith", []))


def _is_spacing_exempt_entry(entry: dict[str, Any] | None) -> bool:
    if not entry:
        return False
    text = str(entry.get("text", "") or "").strip()
    if _is_table_like_entry(entry):
        return True
    if _is_heading(entry):
        return True
    return _is_spacing_exempt_text(text)


def _is_spacing_exempt_text(text: str) -> bool:
    stripped = re.sub(r"\s+", " ", str(text or "").strip())
    if not stripped:
        return False
    if REVISION_HISTORY_LAYOUT_RE.search(stripped):
        return True
    if DOCUMENT_STATUS_STAMP_RE.match(stripped):
        return True
    if NUMBERED_SECTION_TITLE_RE.match(stripped):
        return True
    if TABLE_CELL_PROMPT_RE.match(stripped):
        return True
    if AFFILIATION_STATEMENT_RE.search(stripped) and len(stripped.split()) <= 12:
        return True
    if re.match(r"^\s*\d+(?:\.\d+){0,3}\s*$", stripped):
        return True
    if re.match(r"^[A-Z][A-Za-z ]{1,35}:\s*$", stripped):
        return True
    return False


def _is_pdf_spacing_gap_candidate(entry: dict[str, Any], settings: dict[str, Any]) -> bool:
    if str(entry.get("source_format", "")).lower() != "pdf":
        return False
    text = str(entry.get("text", "") or "").strip()
    if not text:
        return False
    if _is_visual_gap_boundary_entry(entry):
        return False
    if _line_is_ignored(text, settings) or _is_spacing_exempt_entry(entry):
        return False
    if _is_pdf_layout_fragment(entry):
        return False
    return True


def _is_pdf_numbered_outline_spacing_candidate(entry: dict[str, Any] | None) -> bool:
    if not entry or str(entry.get("source_format", "")).lower() != "pdf":
        return False
    text = re.sub(r"\s+", " ", str(entry.get("text", "") or "").strip())
    if not text:
        return False
    if _is_document_metadata_text(text) or _is_spacing_exempt_text(text):
        return False
    marker = _numbered_outline_marker(text)
    if not marker or len(marker.split(".")) < 3:
        return False
    if _is_pdf_table_row_text(text):
        return False
    if _is_pdf_footer_or_metadata_entry(entry):
        return False
    return True


def _is_pdf_section_spacing_candidate(entry: dict[str, Any] | None) -> bool:
    if not entry or str(entry.get("source_format", "")).lower() != "pdf":
        return False
    text = re.sub(r"\s+", " ", str(entry.get("text", "") or "").strip())
    if not text:
        return False
    if _is_document_metadata_text(text):
        return False
    if not _numbered_outline_marker(text):
        return False
    if _is_pdf_table_row_text(text) or _is_pdf_footer_or_metadata_entry(entry):
        return False
    if _is_numbered_reference_list_text(text):
        return False
    return True


def _is_pdf_line_spacing_content_candidate(entry: dict[str, Any] | None) -> bool:
    if not entry or str(entry.get("source_format", "")).lower() != "pdf":
        return False
    text = re.sub(r"\s+", " ", str(entry.get("text", "") or "").strip())
    if not text:
        return False
    if _is_document_metadata_text(text) or _is_spacing_exempt_text(text):
        return False
    if _is_pdf_table_row_text(text) or _is_pdf_footer_or_metadata_entry(entry):
        return False
    if _is_numbered_reference_list_text(text):
        return False
    return True


def _pdf_section_gap_pair(upper: dict[str, Any], lower: dict[str, Any]) -> bool:
    upper_marker = _numbered_outline_marker(str(upper.get("text", "") or ""))
    lower_marker = _numbered_outline_marker(str(lower.get("text", "") or ""))
    if not upper_marker or not lower_marker:
        return False
    if _pdf_numbered_outline_items_are_siblings(upper, lower):
        return False
    upper_parts = upper_marker.split(".")
    lower_parts = lower_marker.split(".")
    if upper_parts[0] != lower_parts[0]:
        return len(upper_parts) >= 3 and len(lower_parts) <= 2 and _pdf_numbered_heading_text(lower)
    return len(upper_parts) >= 3 and len(lower_parts) < len(upper_parts) and _pdf_numbered_heading_text(lower)


def _pdf_section_gap_threshold(
    upper: dict[str, Any],
    lower: dict[str, Any],
    reference_height: float,
    *,
    context_marker: str = "",
) -> float:
    upper_marker = _numbered_outline_marker(str(upper.get("text", "") or "")) or context_marker
    lower_marker = _numbered_outline_marker(str(lower.get("text", "") or ""))
    if upper_marker and lower_marker:
        upper_parts = upper_marker.split(".")
        lower_parts = lower_marker.split(".")
        if len(upper_parts) >= 3 and len(lower_parts) <= 2 and _pdf_numbered_heading_text(lower):
            return max(14.0, reference_height * 1.15)
        if context_marker and len(upper_parts) >= 2 and len(lower_parts) <= 2 and upper_parts[0] != lower_parts[0]:
            return max(14.0, reference_height * 1.15)
    return max(48.0, reference_height * 3.2)


def _pdf_numbered_heading_text(entry: dict[str, Any]) -> bool:
    text = re.sub(r"\s+", " ", str(entry.get("text", "") or "").strip())
    if not text:
        return False
    marker = _numbered_outline_marker(text)
    if not marker:
        return False
    remainder = text[len(marker):].lstrip(" .")
    if not remainder:
        return len(marker.split(".")) <= 2
    words = re.findall(r"[A-Za-z]+", remainder)
    if len(words) > 8:
        heading_prefix = words[:4]
        return len(heading_prefix) >= 2 and sum(1 for word in heading_prefix if word.isupper()) >= 2
    if len(words) >= 2 and words[0].isupper() and words[1].isupper():
        return True
    uppercase_letters = sum(1 for char in remainder if char.isalpha() and char.isupper())
    letters = sum(1 for char in remainder if char.isalpha())
    return letters > 0 and uppercase_letters / max(letters, 1) >= 0.65


def _pdf_numbered_outline_items_are_siblings(upper: dict[str, Any], lower: dict[str, Any]) -> bool:
    upper_marker = _numbered_outline_marker(str(upper.get("text", "") or ""))
    lower_marker = _numbered_outline_marker(str(lower.get("text", "") or ""))
    if not upper_marker or not lower_marker:
        return False
    upper_parts = upper_marker.split(".")
    lower_parts = lower_marker.split(".")
    if len(upper_parts) != len(lower_parts) or len(upper_parts) < 3:
        return False
    return upper_parts[:-1] == lower_parts[:-1]


def _pdf_numbered_outline_parent_run_count(entries: list[dict[str, Any]], target: dict[str, Any]) -> int:
    target_marker = _numbered_outline_marker(str(target.get("text", "") or ""))
    if not target_marker:
        return 0
    target_parts = target_marker.split(".")
    if len(target_parts) < 2:
        return 0
    target_parent = ".".join(target_parts[:-1])
    target_page = int(target.get("page_number", 0) or 0)
    target_x0 = float(target.get("x0", 0.0) or 0.0)
    count = 0
    for entry in entries:
        if int(entry.get("page_number", 0) or 0) != target_page:
            continue
        if abs(float(entry.get("x0", 0.0) or 0.0) - target_x0) > 18.0:
            continue
        marker = _numbered_outline_marker(str(entry.get("text", "") or ""))
        if not marker:
            continue
        parts = marker.split(".")
        if len(parts) == len(target_parts) and ".".join(parts[:-1]) == target_parent:
            count += 1
    return count


def _numbered_outline_marker(text: str) -> str:
    match = re.match(r"^\s*(\d+(?:\.\d+){1,5})\.?(?:\s+|$)", str(text or "").strip())
    return match.group(1) if match else ""


def _is_pdf_layout_fragment(entry: dict[str, Any] | None) -> bool:
    if not entry or str(entry.get("source_format", "")).lower() != "pdf":
        return False
    text = re.sub(r"\s+", " ", str(entry.get("text", "") or "").strip())
    if not text:
        return False
    word_count = len(text.split())
    x0 = float(entry.get("x0", 0.0) or 0.0)
    line_count = max(1, int(entry.get("line_count", 1) or 1))
    if SHORT_BULLET_RE.match(text) or PROCEDURAL_POINT_RE.match(text):
        return True
    if re.match(r"^[a-z]\.\s+", text):
        return True
    if _is_pdf_table_row_text(text):
        return True
    if word_count <= 8 and line_count <= 2:
        return True
    if x0 > 150.0 and word_count <= 18:
        return True
    return False


def _is_pdf_table_row_text(text: str) -> bool:
    stripped = re.sub(r"\s+", " ", str(text or "").strip())
    if not stripped:
        return False
    lower = stripped.lower()
    if _is_numbered_reference_list_text(stripped):
        return True
    if _is_table_label_or_definition_row(stripped):
        return True
    table_signals = (
        "assess potential impact",
        "qc and warehouse",
        "material nature",
        "assignable causes",
        "historical test trends",
        "sampling procedure",
        "storage and transportation",
        "impact on previous lots",
        "ongoing stability",
        "oos/ooot",
        "contract testing laboratory",
    )
    if any(signal in lower for signal in table_signals):
        return True
    if re.match(r"^(?:[a-z]\.|[ivx]+\.)\s+", lower):
        return True
    return False


def _is_table_label_or_definition_row(text: str) -> bool:
    stripped = re.sub(r"\s+", " ", str(text or "").strip())
    if not stripped:
        return False
    if re.match(r"^\d+(?:\.\d+){0,3}\s+[A-Z][A-Z0-9 /&()_-]{2,}:\s*$", stripped):
        return True
    label_match = re.match(r"^([A-Za-z][A-Za-z0-9 /&()_-]{1,45}):\s+", stripped)
    if label_match and len(label_match.group(1).split()) <= 5:
        return True
    return False


def _is_numbered_reference_list_text(text: str) -> bool:
    stripped = re.sub(r"\s+", " ", str(text or "").strip())
    if not stripped:
        return False
    if not re.match(r"^\d+(?:\.\d+){1,5}\.?\s+", stripped):
        return False
    reference_terms = re.search(
        r"\b(?:sop|gop|procedure|manual|standard|guidance|report|form|attachment|annexure?)\b",
        stripped,
        re.IGNORECASE,
    )
    document_code = re.search(r"\b[A-Z]{2,}(?:-[A-Z0-9]+){2,}-\d{3,5}\b", stripped)
    return bool(reference_terms and document_code)


def _is_document_metadata_text(text: str) -> bool:
    stripped = str(text or "").strip()
    if not stripped:
        return False
    word_count = len(re.findall(r"\b\w+\b", stripped))
    if DOCUMENT_METADATA_LINE_RE.search(stripped):
        return word_count <= 18
    if REVISION_HISTORY_LAYOUT_RE.search(stripped):
        return word_count <= 18
    return False


def _manual_page_break_evidence(entries: list[dict], index: int) -> str:
    previous_entry = _nearest_real_text_entry(entries, index, -1)
    next_entry = _nearest_real_text_entry(entries, index, 1)
    previous_text = str((previous_entry or {}).get("text", "") or "").strip()
    next_text = str((next_entry or {}).get("text", "") or "").strip()
    if previous_text and next_text:
        return f"{previous_text} / {next_text}"
    return previous_text or next_text


def _has_source_spacing_metadata(entries: list[dict]) -> bool:
    return any(str(entry.get("source_format", "")).lower() in {"docx", "pdf"} for entry in entries)


def detect_language_shortening_issues(entries: List[dict]) -> List[Issue]:
    issues: List[Issue] = []
    for entry in entries:
        text = str(entry.get("text", "") or "").strip()
        if not text:
            continue
        split_points = _split_verbosity_points(text)
        if len(split_points) > 1:
            for point_text in split_points:
                point_issue = _verbosity_issue_for_point(entry, point_text)
                if point_issue:
                    issues.append(point_issue)
            continue
        source_language_line_count = _source_language_line_count(entry, text)
        if _is_table_like_entry(entry) and not _table_like_entry_has_verbose_prose(entry, text, source_language_line_count):
            continue
        has_minimum_verbose_lines = _meets_verbosity_line_requirement(source_language_line_count, text)
        has_substantive_language_evidence = _entry_has_substantive_language_evidence(entry, text)

        words = re.findall(r"\b\w+\b", text.lower())
        sentences = _sentences(text)
        filler_signal_count = _low_information_signal_count(text)
        repeated_signal_count = _redundant_phrase_count(text)
        vague_signal_count = _vague_phrase_count(text)

        if len(words) >= LOW_INFORMATION_MIN_WORDS:
            unique_ratio = len(set(words)) / max(len(words), 1)
            entropy = _token_entropy(words)
            if (
                unique_ratio <= 0.58
                or entropy <= 3.45
                or filler_signal_count >= 2
                or repeated_signal_count >= 1
            ):
                issues.append(
                    _base_issue(
                        entry,
                        "low_information_density",
                        text,
                        "Compress repeated phrasing and keep only the distinct information needed for the instruction.",
                        issue_name="Shortening some of the language",
                        severity="High" if filler_signal_count >= 3 or unique_ratio <= 0.5 else "Medium",
                        word_count=len(words),
                        unique_token_ratio=unique_ratio,
                        token_entropy=entropy,
                        filler_signal_count=filler_signal_count,
                        suggested_text=_concise_suggestion(text),
                        optimization_score=34 if filler_signal_count >= 3 or unique_ratio <= 0.5 else 22,
                    )
                )

        if len(words) >= 45:
            simple_hits = len(SIMPLE_CONCEPT_RE.findall(text))
            sentence_count = max(len(sentences), 1)
            avg_sentence_length = len(words) / sentence_count
            if simple_hits >= 1 and (avg_sentence_length >= 18 or filler_signal_count >= 2):
                issues.append(
                    _base_issue(
                        entry,
                        "over_explanation",
                        text,
                        "Shorten the explanation to only the minimum detail needed for the concept and task.",
                        issue_name="Shortening some of the language",
                        severity="Very High",
                        simple_concept_hits=simple_hits,
                        average_sentence_length=round(avg_sentence_length, 2),
                        suggested_text=_concise_suggestion(text),
                        optimization_score=36 if avg_sentence_length >= 24 or filler_signal_count >= 3 else 24,
                    )
                )

        if (
            len(words) >= MIN_VERBOSITY_WORD_COUNT
            and has_minimum_verbose_lines
            and not _is_document_metadata_text(text)
        ):
            longest_sentence = max(sentences, key=lambda sentence: len(sentence.split()), default=text)
            issues.append(
                _base_issue(
                    entry,
                    "verbosity_wordiness",
                    text,
                    "Convert this dense paragraph into shorter active sentences or a compact bullet structure while preserving each required action.",
                    issue_name="Shortening some of the language",
                    severity="Very High",
                    word_count=len(words),
                    verbose_sentence=longest_sentence,
                    verbose_source_kind="long_procedural_paragraph",
                    filler_phrases=[phrase for phrase in LANGUAGE_FILLER_PHRASES if phrase in text.lower()],
                    vague_phrases=[phrase for phrase in VAGUE_LANGUAGE_PHRASES if phrase in text.lower()],
                    redundant_phrases=[phrase for phrase in REDUNDANT_LANGUAGE_PHRASES if phrase in text.lower()],
                    suggested_text=_concise_suggestion(text),
                    optimization_score=36,
                )
            )

        if (
            (
                has_minimum_verbose_lines
                or _meets_definition_row_verbosity_line_requirement(source_language_line_count, text)
            )
            and len(words) >= MEDIUM_VERBOSE_WORD_LIMIT
            and _is_definition_or_instruction_verbosity_text(text)
            and not _is_document_metadata_text(text)
        ):
            longest_sentence = max(sentences, key=lambda sentence: len(sentence.split()), default=text)
            issues.append(
                _base_issue(
                    entry,
                    "verbosity_wordiness",
                    text,
                    "Rewrite this long definition or instruction row into a concise, direct statement while preserving the compliance meaning.",
                    issue_name="Shortening some of the language",
                    severity="Very High",
                    word_count=len(words),
                    verbose_sentence=longest_sentence,
                    verbose_source_kind="definition_or_instruction_row",
                    filler_phrases=[phrase for phrase in LANGUAGE_FILLER_PHRASES if phrase in text.lower()],
                    vague_phrases=[phrase for phrase in VAGUE_LANGUAGE_PHRASES if phrase in text.lower()],
                    redundant_phrases=[phrase for phrase in REDUNDANT_LANGUAGE_PHRASES if phrase in text.lower()],
                    suggested_text=_concise_suggestion(text),
                    optimization_score=36,
                )
            )

        if not has_substantive_language_evidence or not has_minimum_verbose_lines:
            continue

        for sentence in sentences:
            sentence_words = sentence.split()
            word_count = len(sentence_words)
            filler_hits = [phrase for phrase in LANGUAGE_FILLER_PHRASES if phrase in sentence.lower()]
            vague_hits = [phrase for phrase in VAGUE_LANGUAGE_PHRASES if phrase in sentence.lower()]
            redundant_hits = [phrase for phrase in REDUNDANT_LANGUAGE_PHRASES if phrase in sentence.lower()]
            if (
                word_count > MEDIUM_VERBOSE_WORD_LIMIT
                or (word_count >= VERBOSE_WORD_LIMIT and len(filler_hits) >= 2)
                or (word_count >= MEDIUM_VERBOSE_WORD_LIMIT and vague_hits)
            ):
                issues.append(
                    _base_issue(
                        entry,
                        "verbosity_wordiness",
                        text,
                        "Convert to short active sentences, cut filler words, and target a 30-40% word reduction for this paragraph.",
                        issue_name="Shortening some of the language",
                        severity=_wordiness_severity(word_count, filler_hits, vague_hits),
                        word_count=word_count,
                        verbose_sentence=sentence,
                        filler_phrases=filler_hits,
                        vague_phrases=vague_hits,
                        redundant_phrases=redundant_hits,
                        suggested_text=_concise_suggestion(sentence),
                        optimization_score=_wordiness_optimization_score(word_count, filler_hits, vague_hits),
                    )
                )

    issues.extend(_find_section_aware_verbosity_issues(entries))
    issues.extend(_find_split_definition_row_verbosity_issues(entries))
    issues.extend(_find_adjacent_redundant_deviation_record_issues(entries))
    issues.extend(_find_repeated_impact_definition_issues(entries))
    return issues


def _find_split_definition_row_verbosity_issues(entries: List[dict]) -> List[Issue]:
    issues: List[Issue] = []
    for index, entry in enumerate(entries[:-1]):
        label_text, definition_start_index = _split_definition_label(entries, index)
        if not _is_split_definition_row_label(label_text):
            continue
        definition_entries = _split_definition_row_definition_entries(entries, definition_start_index)
        if not definition_entries:
            continue
        definition_text = " ".join(
            str(definition_entry.get("text", "") or "").strip()
            for definition_entry in definition_entries
            if str(definition_entry.get("text", "") or "").strip()
        )
        combined_text = f"{label_text} {definition_text}".strip()
        words = re.findall(r"\b\w+\b", combined_text.lower())
        if len(words) < MIN_VERBOSITY_WORD_COUNT:
            continue
        combined_line_count = (
            _source_language_line_count(entry, label_text)
            + sum(
                _source_language_line_count(
                    definition_entry,
                    str(definition_entry.get("text", "") or ""),
                )
                for definition_entry in definition_entries
            )
        )
        if not _meets_definition_row_verbosity_line_requirement(combined_line_count, combined_text):
            continue
        if not _is_definition_or_instruction_verbosity_text(combined_text):
            continue
        combined_entry = dict(entry)
        combined_entry["text"] = combined_text
        combined_entry["line_count"] = combined_line_count
        combined_entry["lines"] = [
            *[str(line) for line in (entry.get("lines") or []) if str(line).strip()],
            *[
                str(line)
                for definition_entry in definition_entries
                for line in (definition_entry.get("lines") or [definition_entry.get("text", "")])
                if str(line).strip()
            ],
        ]
        definition_entry = definition_entries[-1]
        if definition_entry.get("line_end_number"):
            combined_entry["line_end_number"] = definition_entry.get("line_end_number")
        elif definition_entry.get("line_number"):
            combined_entry["line_end_number"] = int(definition_entry.get("line_number", 1) or 1) + max(
                1,
                int(definition_entry.get("line_count", 1) or 1),
            ) - 1
        longest_sentence = max(_sentences(combined_text), key=lambda sentence: len(sentence.split()), default=combined_text)
        issues.append(
            _base_issue(
                combined_entry,
                "verbosity_wordiness",
                combined_text,
                "Rewrite this long definition row into a concise, direct statement while preserving the compliance meaning.",
                issue_name="Shortening some of the language",
                severity="Very High",
                word_count=len(words),
                verbose_sentence=longest_sentence,
                verbose_source_kind="split_definition_row",
                suggested_text=_concise_suggestion(combined_text),
                optimization_score=36,
            )
        )
    return issues


def _split_definition_label(entries: List[dict], index: int) -> tuple[str, int]:
    entry = entries[index]
    label_text = str(entry.get("text", "") or "").strip()
    next_index = index + 1
    if not re.match(r"^[a-z]\.\s+[A-Z][A-Za-z0-9 /&()_-]{2,45}$", label_text):
        return label_text, next_index
    if next_index >= len(entries):
        return label_text, next_index
    continuation = str(entries[next_index].get("text", "") or "").strip()
    if (
        continuation
        and int(entries[next_index].get("page_number", 0) or 0) == int(entry.get("page_number", 0) or 0)
        and not re.search(r"[.!?:;]$", continuation)
        and not re.match(r"^(?:[a-z]|[ivx]+|\d+(?:\.\d+)*)[.)]?\s+", continuation, re.IGNORECASE)
        and _word_count(continuation) <= 4
    ):
        return f"{label_text} {continuation}", next_index + 1
    return label_text, next_index


def _split_definition_row_definition_entries(entries: List[dict], start_index: int) -> list[dict]:
    definition_entries: list[dict] = []
    if start_index >= len(entries):
        return definition_entries
    page_number = int(entries[start_index].get("page_number", 0) or 0)
    for entry in entries[start_index : min(len(entries), start_index + 6)]:
        text = str(entry.get("text", "") or "").strip()
        if not text or entry.get("is_blank_paragraph"):
            break
        if int(entry.get("page_number", 0) or 0) != page_number:
            break
        if definition_entries and (
            _is_split_definition_row_label(text)
            or re.match(r"^\d+(?:\.\d+){1,5}\.?\s+[A-Z]", text)
        ):
            break
        if not definition_entries and _is_heading(entry):
            break
        definition_entries.append(entry)
        combined_text = " ".join(str(item.get("text", "") or "").strip() for item in definition_entries)
        if _word_count(combined_text) >= MIN_VERBOSITY_WORD_COUNT and text.endswith((".", "?", "!")):
            break
    return definition_entries


def _is_split_definition_row_label(text: str) -> bool:
    stripped = re.sub(r"\s+", " ", str(text or "").strip())
    if not stripped:
        return False
    return bool(re.match(r"^[a-z]\.\s+[A-Z][A-Za-z0-9 /&()_-]{2,45}$", stripped))


def _verbosity_issue_for_point(entry: dict[str, Any], point_text: str) -> Issue | None:
    text = str(point_text or "").strip()
    if not text or _is_document_metadata_text(text):
        return None
    words = re.findall(r"\b\w+\b", text.lower())
    is_definition_point = _is_definition_or_instruction_verbosity_text(text)
    if len(words) < MIN_VERBOSITY_WORD_COUNT and not (is_definition_point and len(words) >= MEDIUM_VERBOSE_WORD_LIMIT):
        return None
    sentences = _sentences(text)
    longest_sentence = max(sentences, key=lambda sentence: len(sentence.split()), default=text)
    point_entry = dict(entry)
    point_entry["line_count"] = max(
        1,
        min(
            int(entry.get("line_count", 1) or 1),
            max(1, _estimated_text_lines(text)),
        ),
    )
    return _base_issue(
        point_entry,
        "verbosity_wordiness",
        text,
        "Rewrite this long definition or instruction point into a concise, direct statement while preserving the compliance meaning.",
        issue_name="Shortening some of the language",
        severity="Very High",
        word_count=len(words),
        verbose_sentence=longest_sentence,
        verbose_source_kind="single_definition_point" if is_definition_point else "single_lettered_or_numbered_point",
        suggested_text=_concise_suggestion(text),
        optimization_score=36,
    )


def _split_verbosity_points(text: str) -> list[str]:
    normalized = str(text or "").strip()
    if not normalized:
        return []
    marker_matches = list(re.finditer(r"(?:(?<=^)|(?<=\s))(?:[a-z]|\d+)[.)]\s+(?=[A-Z])", normalized))
    if len(marker_matches) < 2:
        return [normalized]
    points: list[str] = []
    for index, match in enumerate(marker_matches):
        start = match.end()
        end = marker_matches[index + 1].start() if index + 1 < len(marker_matches) else len(normalized)
        point = normalized[start:end].strip(" -;\n\t")
        if point:
            points.append(point)
    return points or [normalized]


def _find_section_aware_verbosity_issues(entries: List[dict]) -> List[Issue]:
    issues: List[Issue] = []
    current_run: list[tuple[int, dict[str, Any]]] = []
    current_key = ""

    def flush_run() -> None:
        nonlocal current_run
        if len(current_run) < 2:
            current_run = []
            return
        for window_size in range(2, min(4, len(current_run)) + 1):
            for start in range(0, len(current_run) - window_size + 1):
                window = current_run[start : start + window_size]
                candidate = _section_aware_verbosity_issue(window)
                if candidate:
                    issues.append(candidate)
                    current_run = []
                    return
        current_run = []

    for index, entry in enumerate(entries):
        text = str(entry.get("text", "") or "").strip()
        if not text or entry.get("is_blank_paragraph") or _is_heading(entry) or _is_table_like_entry(entry):
            flush_run()
            current_key = ""
            continue
        key = _merge_point_section_key(entries, index, entry, text)
        if current_run and key != current_key:
            flush_run()
        current_key = key
        current_run.append((index, entry))
    flush_run()
    return issues


def _section_aware_verbosity_issue(window: list[tuple[int, dict[str, Any]]]) -> Issue | None:
    entries = [entry for _index, entry in window]
    texts = [str(entry.get("text", "") or "").strip() for entry in entries if str(entry.get("text", "") or "").strip()]
    combined = " ".join(texts).strip()
    if not combined:
        return None
    if _contains_multiple_table_definition_rows(combined):
        return None
    total_lines = sum(_source_language_line_count(entry, str(entry.get("text", "") or "")) for entry in entries)
    if not _meets_verbosity_line_requirement(total_lines, combined):
        return None
    words = re.findall(r"\b\w+\b", combined.lower())
    if len(words) < MIN_VERBOSITY_WORD_COUNT:
        return None
    sentences = _sentences(combined)
    average_sentence_length = len(words) / max(len(sentences), 1)
    if not (
        _is_definition_or_instruction_verbosity_text(combined)
        or _low_information_signal_count(combined) >= 2
        or average_sentence_length >= 18
    ):
        return None
    first = dict(entries[0])
    first["line_count"] = total_lines
    first["line_end_number"] = int(entries[-1].get("line_number", first.get("line_number", 1)) or first.get("line_number", 1)) + max(1, int(entries[-1].get("line_count", 1) or 1)) - 1
    issue = _base_issue(
        first,
        "verbosity_wordiness",
        combined,
        "Rewrite this section content into shorter active sentences while preserving each required action and definition.",
        issue_name="Shortening some of the language",
        severity="Very High",
        source_line_count=total_lines,
        line_end_number=first["line_end_number"],
        citation=_format_issue_citation(
            int(first.get("page_number", 1) or 1),
            int(first.get("line_number", 1) or 1),
            int(first["line_end_number"]),
            int(first.get("paragraph_number", 1) or 1),
        ),
        word_count=len(words),
        verbose_sentence=max(sentences, key=lambda sentence: len(sentence.split()), default=combined),
        verbose_source_kind="section_aware_combined_text",
        suggested_text=_concise_suggestion(combined),
        optimization_score=36,
    )
    return issue


def _contains_multiple_table_definition_rows(text: str) -> bool:
    normalized = re.sub(r"\s+", " ", str(text or "").strip())
    if not normalized:
        return False
    row_markers = list(re.finditer(r"(?:(?<=^)|(?<=\s))[a-z]\.\s+[A-Z][A-Za-z0-9 /&()_-]{1,45}\s+(?=(?:is|are|means|refers|testing|an?|the)\b)", normalized, re.IGNORECASE))
    return len(row_markers) > 1


def _find_adjacent_redundant_deviation_record_issues(entries: List[dict]) -> List[Issue]:
    issues: List[Issue] = []
    for index, entry in enumerate(entries[:-1]):
        text = str(entry.get("text", "") or "").strip()
        next_entry = entries[index + 1]
        next_text = str(next_entry.get("text", "") or "").strip()
        combined = f"{text} {next_text}".strip()
        lower = combined.lower()
        if not text or not next_text:
            continue
        if int(entry.get("page_number", 0) or 0) != int(next_entry.get("page_number", 0) or 0):
            continue
        if not (
            "single record" in lower
            and "separate deviation records" in lower
            and "multiple deviations" in lower
        ):
            continue
        issues.append(
            _base_issue(
                entry,
                "verbosity_wordiness",
                combined,
                "Compress the repeated deviation-record guidance into two direct sentences while preserving separate-record and grouping rules.",
                issue_name="Shortening some of the language",
                severity="Very High",
                word_count=len(re.findall(r"\b\w+\b", combined)),
                verbose_sentence=combined,
                suggested_text=_concise_suggestion(combined),
                optimization_score=34,
            )
        )
    return issues


def _find_repeated_impact_definition_issues(entries: List[dict]) -> List[Issue]:
    issues: List[Issue] = []
    current_run: list[dict] = []

    def flush_run() -> None:
        nonlocal current_run
        if len(current_run) >= 3:
            first = current_run[0]
            preview = " ".join(str(entry.get("text", "") or "").strip() for entry in current_run[:6])
            issues.append(
                _base_issue(
                    first,
                    "verbosity_wordiness",
                    preview,
                    "Consolidate repeated impact definitions and remove repeated 'Impact refers to' phrasing while preserving each impact category.",
                    issue_name="Shortening some of the language",
                    severity="Very High",
                    repeated_definition_starter_count=len(current_run),
                    word_count=len(re.findall(r"\b\w+\b", preview)),
                    verbose_sentence=preview,
                    suggested_text=_concise_suggestion(preview),
                    optimization_score=36,
                )
            )
        current_run = []

    for entry in entries:
        text = str(entry.get("text", "") or "").strip()
        if _is_repeated_impact_definition_entry(text):
            current_run.append(entry)
            continue
        if current_run and _is_repeated_impact_definition_continuation(text):
            current_run.append(entry)
            continue
        flush_run()
    flush_run()
    return issues


def _is_repeated_impact_definition_entry(text: str) -> bool:
    lower = re.sub(r"\s+", " ", str(text or "").lower())
    return bool(re.search(r"\bimpacts?\b.*:\s*(?:impact refers to|impacts?)\b", lower))


def _is_repeated_impact_definition_continuation(text: str) -> bool:
    lower = re.sub(r"\s+", " ", str(text or "").lower())
    return bool(re.search(r"\b(?:failure|breakdown|deviation impacting|unintended introduction|major breakdown)\b", lower))


def _short_spacing_issues(run: list[dict]) -> List[Issue]:
    if len(run) < MIN_SHORT_SPACING_RUN:
        return []
    first = run[0]
    preview = " / ".join(entry.get("text", "") for entry in run[:6])
    return [
        _base_issue(
            first,
            "verbosity_wordiness",
            preview,
            "Small points or short steps written line by line should be combined into one clear sentence when they belong to the same instruction or idea.",
            issue_name="Shortening some of the language",
            severity="Very High",
            short_paragraph_count=len(run),
            suggested_text=" ".join(entry.get("text", "").strip() for entry in run if str(entry.get("text", "")).strip()),
            optimization_score=min(30, 12 + len(run) * 3),
        )
    ]


def _blank_spacing_issues(
    run: list[dict],
    previous_entry: dict[str, Any] | None = None,
    next_entry: dict[str, Any] | None = None,
) -> List[Issue]:
    if not run:
        return []
    if (previous_entry is not None and _is_table_like_entry(previous_entry)) or (
        next_entry is not None and _is_table_like_entry(next_entry)
    ):
        return []
    if previous_entry is None:
        return []
    first = previous_entry
    blank_count = len(run)
    evidence = _spacing_evidence_before_gap(
        previous_entry,
        gap_length=f"{blank_count} blank line{'s' if blank_count != 1 else ''}",
    )
    return [
        _base_issue(
            first,
            "formatting_inefficiency",
            evidence or str(previous_entry.get("text", "") or "").strip(),
            "Reduce extra blank space between sections or paragraphs unless the publishing format explicitly requires it.",
            issue_name="Extra blank lines detected",
            severity="High",
            spacing_issue_kind="blank_gaps",
            blank_paragraph_count=blank_count,
            evidence_text=evidence,
            next_context=str((next_entry or {}).get("text", "") or "").strip(),
            optimization_score=28 if blank_count >= 3 else 20 if blank_count >= 2 else 12,
        )
    ]


def _is_short_spacing_candidate(entry: dict[str, Any], word_count: int | None = None) -> bool:
    text = str(entry.get("text", "") or "").strip()
    if not text:
        return False
    if _is_visual_gap_boundary_entry(entry):
        return False
    if _is_table_like_entry(entry):
        return False
    if _is_heading(entry):
        return False
    if re.match(r"^\s*([-*]|\d+[.)])\s+", text):
        return False
    candidate_word_count = word_count if word_count is not None else len(text.split())
    return 0 < candidate_word_count <= MAX_SHORT_SPACING_WORDS and int(entry.get("line_count", 1) or 1) <= 1


def _estimated_vertical_blank_lines(entry: dict[str, Any]) -> int:
    if (
        entry.get("is_blank_paragraph")
        or entry.get("has_manual_page_break")
        or _is_table_like_entry(entry)
        or _is_visual_gap_boundary_entry(entry)
    ):
        return 0
    gap_before = float(entry.get("gap_before", 0.0) or 0.0)
    line_height = float(entry.get("line_height", 0.0) or 0.0)
    if gap_before <= 0 or line_height <= 0:
        return 0
    if gap_before <= MIN_VERTICAL_GAP_POINTS:
        return 0
    return max(1, int(round(gap_before / max(line_height, 1.0))))


def _internal_blank_line_runs(text: str) -> list[tuple[int, str]]:
    lines = str(text or "").splitlines()
    if len(lines) < 3:
        return []

    runs: list[tuple[int, str]] = []
    run_start: int | None = None
    for index, line in enumerate(lines):
        if not line.strip():
            if run_start is None:
                run_start = index
            continue
        if run_start is not None:
            blank_count = index - run_start
            if blank_count >= 2:
                start = max(0, run_start - 1)
                end = min(len(lines), index + 1)
                snippet = "\n".join(lines[start:end]).strip() or f"[{blank_count} blank lines]"
                runs.append((blank_count, snippet))
            run_start = None

    if run_start is not None:
        blank_count = len(lines) - run_start
        if blank_count >= 2:
            start = max(0, run_start - 1)
            snippet = "\n".join(lines[start:]).strip() or f"[{blank_count} blank lines]"
            runs.append((blank_count, snippet))

    return runs


def _formatting_blank_line_severity(blank_count: int) -> str:
    if blank_count >= 3:
        return "High"
    if blank_count >= 2:
        return "Medium"
    return "Medium-Low"


def _is_table_spacing_boundary(previous_entry: dict[str, Any], next_entry: dict[str, Any]) -> bool:
    return _is_table_like_entry(previous_entry) or _is_table_like_entry(next_entry)


def _is_image_block_entry(entry: dict[str, Any] | None) -> bool:
    if not entry:
        return False
    if str(entry.get("block_type", "") or "").lower() == "image":
        return True
    return bool(str(entry.get("image_path", "") or "").strip())


def _is_visual_gap_boundary_entry(entry: dict[str, Any] | None) -> bool:
    return _is_image_block_entry(entry) or _is_image_placeholder_entry(entry)




def _is_image_placeholder_entry(entry: dict[str, Any] | None) -> bool:
    if not entry:
        return False
    text = str(entry.get("text", "") or "").strip()
    if not text:
        return False
    return bool(IMAGE_PLACEHOLDER_RE.match(text))


def _should_ignore_spacing_gap(previous_entry: dict[str, Any] | None, next_entry: dict[str, Any] | None) -> bool:
    if previous_entry is None or next_entry is None:
        return False
    if _is_visual_gap_boundary_entry(previous_entry) or _is_visual_gap_boundary_entry(next_entry):
        return True
    return _looks_like_sentence_continuation(previous_entry, next_entry)


def _looks_like_sentence_continuation(previous_entry: dict[str, Any], next_entry: dict[str, Any]) -> bool:
    previous_text = str(previous_entry.get("text", "") or "").strip()
    next_text = str(next_entry.get("text", "") or "").strip()
    if not previous_text or not next_text:
        return False
    if previous_text.endswith((".", "?", "!", ":", ";")):
        return False
    first_token_match = re.match(r'^[("“\'\[]*([A-Za-z0-9]+)', next_text)
    if not first_token_match:
        return False
    first_token = first_token_match.group(1)
    if first_token.islower():
        return True
    continuation_words = {
        "and", "or", "but", "to", "for", "of", "with", "in", "on", "by", "from", "as",
        "that", "which", "who", "when", "where", "while", "because", "if", "then", "than",
        "into", "onto", "via", "through", "within", "without", "using", "including",
    }
    return first_token.lower() in continuation_words


def _image_entries_are_related(
    entries: list[dict[str, Any]],
    left_index: int,
    left_entry: dict[str, Any],
    right_index: int,
    right_entry: dict[str, Any],
) -> bool:
    if not _is_image_block_entry(left_entry) or not _is_image_block_entry(right_entry):
        return False
    if _is_likely_logo_image(left_entry) or _is_likely_logo_image(right_entry):
        return False
    left_page = int(left_entry.get("page_number", 0) or 0)
    right_page = int(right_entry.get("page_number", 0) or 0)
    if abs(left_page - right_page) > 1:
        return False
    if right_index - left_index > 12:
        return False
    left_section = _section_number_for_entry(entries, left_index)
    right_section = _section_number_for_entry(entries, right_index)
    if not left_section or not right_section or left_section != right_section:
        return False
    if not _image_is_small_enough_for_two_column(left_entry) or not _image_is_small_enough_for_two_column(right_entry):
        return False
    if _image_contains_too_much_detail(left_entry) or _image_contains_too_much_detail(right_entry):
        return False
    if _image_order_mandatory(entries, left_index, right_index):
        return False
    return True


def _image_is_small_enough_for_two_column(entry: dict[str, Any]) -> bool:
    width = float(entry.get("image_width", 0.0) or 0.0)
    height = float(entry.get("image_height", 0.0) or 0.0)
    if width <= 0 or height <= 0:
        return False
    if width <= 420 and height <= 420:
        return True
    if width <= 560 and height <= 460:
        return True
    return (width / max(height, 1.0)) >= 1.35 and width <= 620 and height <= 500


def _is_likely_logo_image(entry: dict[str, Any] | None) -> bool:
    if not entry or not _is_image_block_entry(entry):
        return False

    width = float(entry.get("image_width", 0.0) or 0.0)
    height = float(entry.get("image_height", 0.0) or 0.0)
    pixel_size = _image_pixel_size(str(entry.get("image_path", "") or "").strip())
    if pixel_size and (width <= 120 or height <= 120):
        width, height = float(pixel_size[0]), float(pixel_size[1])
    if width <= 0 or height <= 0:
        return False

    text = f"{entry.get('text', '')} {entry.get('image_caption', '')}".lower()
    if any(token in text for token in ("logo", "brand", "branding", "watermark", "letterhead", "header logo")):
        return True

    aspect_ratio = width / max(height, 1.0)
    area = width * height
    line_number = int(entry.get("line_number", 0) or 0)

    # Ignore small banner-style images near the top of the page, which are commonly logos/letterheads.
    if line_number and line_number <= 3 and area <= 40000 and (aspect_ratio >= 2.2 or height <= 120):
        return True

    # Ignore very small decorative branding images even when position metadata is limited.
    if area <= 18000 and (aspect_ratio >= 1.8 or height <= 90):
        return True

    return False


def _image_contains_too_much_detail(entry: dict[str, Any]) -> bool:
    text = f"{entry.get('text', '')} {entry.get('image_caption', '')}".lower()
    return any(token in text for token in ("approval", "signature", "metadata", "header", "footer", "table"))


def _image_order_mandatory(entries: list[dict[str, Any]], left_index: int, right_index: int) -> bool:
    nearby = " ".join(
        str(entries[index].get("text", "") or "").lower()
        for index in range(max(0, left_index - 1), min(len(entries), right_index + 2))
        if not _is_image_block_entry(entries[index])
    )
    return any(token in nearby for token in ("step 1", "step 2", "first", "second", "before", "after", "warning", "safety", "must"))


def _section_number_for_entry(entries: list[dict[str, Any]], entry_index: int) -> str:
    for index in range(entry_index, -1, -1):
        if _is_heading(entries[index]):
            heading_text = str(entries[index].get("text", "") or "").strip()
            match = re.match(r"^(\d+(?:\.\d+)*)", heading_text)
            return match.group(1) if match else heading_text
    return ""


def _image_group_confidence_bonus(entries: list[dict[str, Any]], group: list[tuple[int, dict[str, Any]]]) -> float:
    first_index = group[0][0]
    last_index = group[-1][0]
    nearby = " ".join(
        str(entries[index].get("text", "") or "").lower()
        for index in range(max(0, first_index - 1), min(len(entries), last_index + 2))
        if not _is_image_block_entry(entries[index])
    )
    bonus = 0.0
    if any(token in nearby for token in ("screenshot", "screen", "image", "figure", "visual", "example")):
        bonus += 0.1
    if not _image_order_mandatory(entries, first_index, last_index):
        bonus += 0.05
    return bonus


def _optimization_score_for_issue(issue: Issue) -> int:
    severity = str(issue.get("severity") or "")
    defaults = {
        "Very High": 35,
        "High": 28,
        "Medium-High": 22,
        "Medium": 18,
        "Medium-Low": 14,
        "Low": 10,
    }
    return defaults.get(severity, 18)


def _entry_structure_shape(entry: dict[str, Any]) -> dict[str, Any]:
    text = str(entry.get("text", "") or "")
    lines = [line.strip() for line in (entry.get("lines") or text.splitlines()) if line.strip()]
    return {
        "lines": lines,
        "structured_lines": [line for line in lines if LABEL_VALUE_RE.search(line)],
        "repeated_labels": re.findall(r"\b[A-Za-z][A-Za-z0-9 /_-]{1,40}\s*:", text),
        "role_step_words": re.findall(
            r"\b(role|roles|step|steps|responsibility|responsibilities|comparison|compare|versus|vs)\b",
            text,
            re.IGNORECASE,
        ),
    }


def _is_table_like_entry(entry: dict[str, Any]) -> bool:
    shape = _entry_structure_shape(entry)
    return len(shape["structured_lines"]) >= 3 or len(shape["repeated_labels"]) >= 3


@lru_cache(maxsize=1)
def _load_spacy_model():
    try:
        spacy = importlib.import_module("spacy")
        return spacy.load("en_core_web_sm")
    except Exception:
        return None


def _is_passive_sentence(sentence: str) -> bool:
    nlp = _load_spacy_model()
    if nlp is not None:
        doc = nlp(sentence)
        return _span_is_passive_sentence(doc)
    return bool(PASSIVE_RE.search(sentence))


def _span_is_passive_sentence(span) -> bool:
    if any(token.dep_ in {"auxpass", "nsubjpass"} for token in span):
        return True
    for token in span:
        if token.lemma_.lower() == "be" and token.pos_ in {"AUX", "VERB"}:
            if any(child.tag_ == "VBN" for child in token.head.children) or token.head.tag_ == "VBN":
                return True
    return bool(PASSIVE_RE.search(span.text))


def _is_heading(entry: dict) -> bool:
    if entry.get("is_heading"):
        return True
    text = entry.get("text", "").strip()
    if not text or text.endswith((".", "?", "!")):
        return False
    return len(text.split()) <= 10 and bool(re.match(r"^\d+(?:\.\d+){0,4}\s+\S+|^[A-Z][A-Za-z0-9 /&-]+$", text))


def _heading_depth(entry: dict) -> int:
    style_name = str(entry.get("style_name") or "")
    style_match = re.search(r"heading\s+(\d+)", style_name, re.IGNORECASE)
    if style_match:
        return int(style_match.group(1))

    text = entry.get("text", "").strip()
    number_match = re.match(r"^(\d+(?:\.\d+)*)\s+", text)
    if number_match:
        return number_match.group(1).count(".") + 1
    return 1


def _section_preview(heading: dict, body_entries: list[dict]) -> str:
    parts = [heading.get("text", "")]
    parts.extend(entry.get("text", "") for entry in body_entries[:2])
    return " / ".join(part for part in parts if part)


def _section_candidates(entries: list[dict]) -> list[dict]:
    headings = [index for index, entry in enumerate(entries) if _is_heading(entry)]
    sections: list[dict] = []
    for heading_pos, entry_index in enumerate(headings):
        heading = entries[entry_index]
        next_index = headings[heading_pos + 1] if heading_pos + 1 < len(headings) else len(entries)
        body_entries = [entry for entry in entries[entry_index + 1 : next_index] if str(entry.get("text", "")).strip() and not _is_table_like_entry(entry)]
        parts = [str(heading.get("text", "")).strip()]
        parts.extend(str(entry.get("text", "")).strip() for entry in body_entries[:4] if str(entry.get("text", "")).strip())
        section_text = " ".join(part for part in parts if part).strip()
        if len(section_text.split()) >= SECTION_DUPLICATION_MIN_WORDS:
            sections.append({"entry": heading, "text": section_text})
    return sections


def _bullet_list_shape(lines: list[str]) -> str:
    bullet_lines = [line for line in lines if re.match(r"^\s*([-*]|\d+[.)])\s+", line)]
    if len(bullet_lines) < 3:
        return ""
    normalized = [_normalize(re.sub(r"^\s*([-*]|\d+[.)])\s+", "", line)) for line in bullet_lines]
    return "|".join(sorted(normalized))


def _normalize(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9\s]", " ", text.lower())).strip()


def _sentences(text: str) -> List[str]:
    return [match.group(0).strip() for match in SENTENCE_RE.finditer(text) if match.group(0).strip()]


def _token_entropy(words: list[str]) -> float:
    if not words:
        return 0.0
    counts = defaultdict(int)
    for word in words:
        counts[word] += 1
    total = float(len(words))
    entropy = 0.0
    for count in counts.values():
        probability = count / total
        entropy -= probability * math.log2(probability)
    return entropy


def _issue_meets_minimum_length(issue: Issue) -> bool:
    text = str(issue.get("original_text", "") or "").strip()
    if not text:
        return False
    if str(issue.get("issue_type", "") or "") == "semantic_redundancy" and issue.get("mergeable_points"):
        return True
    if str(issue.get("issue_type", "") or "") == "verbosity_wordiness" and issue.get("short_paragraph_count") is not None:
        return int(issue.get("short_paragraph_count", 0) or 0) >= MIN_LANGUAGE_ISSUE_SOURCE_LINES
    if str(issue.get("issue_type", "") or "") == "image_detection":
        return True
    if str(issue.get("issue_type", "") or "") == "merge_content":
        return True
    if str(issue.get("issue_type", "") or "") == "table_padding":
        return True
    if str(issue.get("issue_type", "") or "") == "structural_misfit" and issue.get("structural_misfit_kind") in {
        "table_to_paragraph",
        "table_reversal",
    }:
        return True
    if str(issue.get("issue_type", "") or "") == "formatting_inefficiency":
        is_section_transition_gap = bool(issue.get("section_transition_gap"))
        evidence_text = " ".join(
            str(issue.get(key, "") or "")
            for key in ("original_text", "evidence_text", "next_context")
        )
        if not is_section_transition_gap and (
            _is_spacing_exempt_text(evidence_text) or _is_document_metadata_text(evidence_text)
        ):
            return False
        if not is_section_transition_gap and _is_numbered_reference_list_text(evidence_text):
            return False
        if not is_section_transition_gap and _is_pdf_table_row_text(evidence_text):
            return False
        if str(issue.get("spacing_source", "") or "").lower().startswith("pdf"):
            measured_gap = max(
                float(issue.get("measured_gap_points", 0.0) or 0.0),
                float(issue.get("max_measured_value", 0.0) or 0.0),
            )
            min_pdf_gap = float(issue.get("allowed_threshold", 48.0) or 48.0)
            if str(issue.get("spacing_issue_kind", "") or "") != "section_block_gap":
                min_pdf_gap = max(48.0, min_pdf_gap)
            if measured_gap and measured_gap <= min_pdf_gap:
                return False
        if issue.get("short_paragraph_count") is not None:
            return int(issue.get("short_paragraph_count", 0) or 0) >= MIN_SHORT_SPACING_RUN
        return bool(text)
    if str(issue.get("issue_type", "") or "") in {"passive_voice", "passive_voice_overuse"}:
        detected_line_count = int(issue.get("detected_source_line_count", 0) or 0)
        if detected_line_count < MIN_PASSIVE_VOICE_SOURCE_LINES:
            return False
        return _passive_sentence_has_actionable_evidence(
            text,
            [str(issue.get("passive_sentence", "") or text)],
        )
    source_line_count = max(0, int(issue.get("source_line_count", 0) or 0))
    if str(issue.get("issue_type", "") or "") in {"verbosity_wordiness", "over_explanation", "low_information_density"}:
        return _language_issue_has_substantive_evidence(issue, source_line_count, text)
    return max(source_line_count, _estimated_text_lines(text)) >= MIN_FLAGGED_TEXT_LINES


def _entry_has_minimum_language_lines(entry: dict[str, Any], text: str) -> bool:
    return _source_language_line_count(entry, text) >= MIN_LANGUAGE_ISSUE_SOURCE_LINES


def _entry_has_substantive_language_evidence(entry: dict[str, Any], text: str) -> bool:
    if _entry_has_minimum_language_lines(entry, text):
        return True
    if _is_document_metadata_text(text):
        return False
    word_count = len(re.findall(r"\b\w+\b", str(text or "")))
    return word_count >= MEDIUM_VERBOSE_WORD_LIMIT


def _language_issue_has_substantive_evidence(issue: Issue, source_line_count: int, text: str) -> bool:
    if (
        str(issue.get("verbose_source_kind", "") or "") not in {"single_lettered_or_numbered_point", "single_definition_point"}
        and _has_combined_lettered_or_numbered_points(text)
    ):
        return False
    if str(issue.get("issue_type", "") or "") == "verbosity_wordiness":
        word_count = int(issue.get("word_count", 0) or 0)
        if word_count <= 0:
            word_count = len(re.findall(r"\b\w+\b", text))
        if str(issue.get("verbose_source_kind", "") or "") == "single_definition_point":
            return word_count >= MEDIUM_VERBOSE_WORD_LIMIT
        if word_count < MIN_VERBOSITY_WORD_COUNT:
            return False
        if str(issue.get("verbose_source_kind", "") or "") == "single_lettered_or_numbered_point":
            return True
        if str(issue.get("verbose_source_kind", "") or "") in {"definition_or_instruction_row", "split_definition_row"}:
            return _meets_definition_row_verbosity_line_requirement(source_line_count, text)
        return _meets_verbosity_line_requirement(source_line_count, text)
    if source_line_count >= MIN_LANGUAGE_ISSUE_SOURCE_LINES:
        return True
    if _is_document_metadata_text(text):
        return False
    word_count = int(issue.get("word_count", 0) or 0)
    if word_count <= 0:
        word_count = len(re.findall(r"\b\w+\b", text))
    if word_count >= MEDIUM_VERBOSE_WORD_LIMIT:
        return True
    signal_count = (
        int(issue.get("filler_signal_count", 0) or 0)
        + len(issue.get("filler_phrases") or [])
        + len(issue.get("vague_phrases") or [])
        + len(issue.get("redundant_phrases") or [])
        + int(issue.get("simple_concept_hits", 0) or 0)
    )
    return word_count >= VERBOSE_WORD_LIMIT and signal_count > 0


def _has_combined_lettered_or_numbered_points(text: str) -> bool:
    return len(_split_verbosity_points(str(text or ""))) > 1


def _passive_sentence_has_actionable_evidence(sentence: str, passive_sentences: list[str]) -> bool:
    text = str(sentence or "").strip()
    if not text or _is_document_metadata_text(text):
        return False
    if _has_strong_passive_rewrite_signal(text):
        return True
    word_count = len(re.findall(r"\b\w+\b", text))
    passive_signal_count = len(
        re.findall(
            r"\b(?:is|was|were|are|been|being|be|must be|shall be|will be|should be|has been|have been)\b",
            text,
            re.IGNORECASE,
        )
    )
    return word_count >= 12 or passive_signal_count >= 2 or len(passive_sentences) >= 2


def _entry_text_line_count(entry: dict[str, Any], text: str) -> int:
    explicit_lines = len([line for line in str(text or "").splitlines() if line.strip()])
    matched_lines = _matched_entry_line_count(entry, text)
    # Passive-voice eligibility must use real source/display lines only.
    # Long single sentences should not pass by word-count inference.
    return max(matched_lines, explicit_lines)


def _source_language_line_count(entry: dict[str, Any], text: str) -> int:
    explicit_lines = len([line for line in str(text or "").splitlines() if line.strip()])
    matched_lines = _matched_entry_line_count(entry, text)
    if matched_lines:
        return max(matched_lines, explicit_lines)
    if entry.get("lines"):
        rendered_lines = len([line for line in (entry.get("lines") or []) if str(line or "").strip()])
        return max(rendered_lines, explicit_lines)
    return max(max(0, int(entry.get("line_count", 0) or 0)), explicit_lines)


def _meets_verbosity_line_requirement(source_line_count: int, text: str) -> bool:
    return (
        int(source_line_count or 0) >= MIN_VERBOSITY_EVIDENCE_LINES
        and _estimated_text_lines(text) >= MIN_VERBOSITY_EVIDENCE_LINES
    )


def _meets_definition_row_verbosity_line_requirement(source_line_count: int, text: str) -> bool:
    return int(source_line_count or 0) >= 3 and _estimated_text_lines(text) >= MIN_VERBOSITY_EVIDENCE_LINES


def _matched_entry_line_count(entry: dict[str, Any], text: str) -> int:
    lines = [str(line or "").strip() for line in (entry.get("lines") or []) if str(line or "").strip()]
    target = _compact_match_text(text)
    if not lines or not target:
        return 0
    for offset in range(len(lines)):
        combined = ""
        for end_offset in range(offset, len(lines)):
            combined += _compact_match_text(lines[end_offset])
            if combined == target or target in combined:
                return end_offset - offset + 1
            if len(combined) >= len(target) and target not in combined:
                break
    return 0


def _estimated_text_lines(text: str) -> int:
    normalized = str(text or "").strip()
    if not normalized:
        return 0
    explicit_lines = len([line for line in normalized.splitlines() if line.strip()])
    word_count = len(normalized.split())
    inferred_lines = max(1, math.ceil(word_count / 12))
    return max(explicit_lines, inferred_lines)
