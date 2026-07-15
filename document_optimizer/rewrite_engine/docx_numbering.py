"""OOXML numbering resolver — reconstructs Word list labels from numbering.xml."""
from __future__ import annotations

import re
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from docx.oxml.ns import qn

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def iter_paragraphs_in_document_order(document):
    """Yield body and table-cell paragraphs in OOXML document order."""
    for paragraph, _meta in iter_paragraphs_with_table_meta(document):
        yield paragraph


def iter_paragraphs_with_table_meta(document):
    """Yield `(Paragraph, table_meta)` in OOXML document order.

    ``table_meta`` is always a dict with:
    - ``in_table`` (bool)
    - ``table_index`` (int, -1 when not in a table)
    - ``row_index`` / ``cell_index`` (int, -1 when not in a table)
    """
    from docx.text.paragraph import Paragraph

    table_counter = 0

    def walk_table(tbl_element):
        nonlocal table_counter
        table_index = table_counter
        table_counter += 1
        for row_index, tr in enumerate(tbl_element.findall(qn("w:tr"))):
            cell_index = 0
            for tc in tr.findall(qn("w:tc")):
                for child in list(tc):
                    if child.tag == qn("w:p"):
                        yield (
                            Paragraph(child, document),
                            {
                                "in_table": True,
                                "table_index": table_index,
                                "row_index": row_index,
                                "cell_index": cell_index,
                            },
                        )
                    elif child.tag == qn("w:tbl"):
                        yield from walk_table(child)
                cell_index += 1

    for child in document.element.body:
        if child.tag == qn("w:p"):
            yield (
                Paragraph(child, document),
                {
                    "in_table": False,
                    "table_index": -1,
                    "row_index": -1,
                    "cell_index": -1,
                },
            )
        elif child.tag == qn("w:tbl"):
            yield from walk_table(child)


@dataclass(frozen=True)
class NumberingLevelDef:
    ilvl: int
    num_fmt: str
    lvl_text: str
    start: int
    is_lgl: bool = False


def count_numpr_in_docx(docx_path: Path) -> int:
    """Count w:numPr occurrences in word/document.xml."""
    try:
        with zipfile.ZipFile(docx_path) as archive:
            document_xml = archive.read("word/document.xml").decode("utf-8", errors="ignore")
        return document_xml.count("numPr")
    except Exception:
        return 0


def preview_numbering_is_corrupt(preview_path: Path, source_path: Path) -> bool:
    """True when preview DOCX lost numbering relative to the uploaded original."""
    source_count = count_numpr_in_docx(source_path)
    if source_count <= 0:
        return False
    preview_count = count_numpr_in_docx(preview_path)
    return preview_count < max(1, int(source_count * 0.5))


_ROMAN_MAP = (
    (1000, "M"),
    (900, "CM"),
    (500, "D"),
    (400, "CD"),
    (100, "C"),
    (90, "XC"),
    (50, "L"),
    (40, "XL"),
    (10, "X"),
    (9, "IX"),
    (5, "V"),
    (4, "IV"),
    (1, "I"),
)


def _to_roman(value: int, *, upper: bool = True) -> str:
    if value <= 0:
        return str(value)
    result: list[str] = []
    remaining = value
    for threshold, numeral in _ROMAN_MAP:
        while remaining >= threshold:
            result.append(numeral)
            remaining -= threshold
    text = "".join(result)
    return text if upper else text.lower()


def _to_letter(value: int, *, upper: bool = True) -> str:
    if value <= 0:
        return str(value)
    letters: list[str] = []
    current = value
    while current > 0:
        current, remainder = divmod(current - 1, 26)
        letter = chr(ord("A" if upper else "a") + remainder)
        letters.append(letter)
    return "".join(reversed(letters))


def _format_counter(value: int, num_fmt: str, *, is_lgl: bool = False) -> str:
    fmt = str(num_fmt or "decimal").strip().lower()
    if fmt == "bullet":
        return ""
    if fmt in {"decimal", "decimalzero", "decimalZero"}:
        return str(value)
    if fmt == "upperroman":
        return _to_roman(value, upper=True)
    if fmt == "lowerroman":
        return _to_roman(value, upper=False)
    if fmt == "upperletter":
        return _to_letter(value, upper=True)
    if fmt == "lowerletter":
        return _to_letter(value, upper=False)
    if fmt == "ordinal":
        suffix = {1: "st", 2: "nd", 3: "rd"}.get(value % 10 if value % 100 not in {11, 12, 13} else 0, "th")
        return f"{value}{suffix}"
    if fmt == "cardinaltext":
        return str(value)
    if fmt == "ordinaltext":
        return str(value)
    return str(value)


class DocxNumberingResolver:
    """Track Word list counters and render labels from numbering.xml + effective numPr."""

    def __init__(self, document) -> None:
        self._abstract_levels: dict[int, dict[int, NumberingLevelDef]] = {}
        self._num_to_abstract: dict[int, int] = {}
        self._num_level_overrides: dict[int, dict[int, NumberingLevelDef]] = {}
        self._style_numpr: dict[str, tuple[int, int]] = {}
        self._style_based_on: dict[str, str] = {}
        self._counters: dict[int, list[int]] = {}
        self._counter_initialized: dict[int, list[bool]] = {}
        self._load_numbering(document)
        self._load_styles(document)

    def _label_for_paragraph_advance(self, paragraph) -> str:
        effective = self.effective_numpr(paragraph)
        if effective is None:
            return ""
        num_id, ilvl = effective
        return self._advance_and_format(num_id, ilvl)

    def consume_table_numbering(self, table_element, document) -> None:
        """Advance counters for numbered paragraphs inside a table block."""
        from docx.text.paragraph import Paragraph

        for paragraph_element in table_element.iter(qn("w:p")):
            self._label_for_paragraph_advance(Paragraph(paragraph_element, document))

    def label_for_paragraph(self, paragraph) -> str:
        return self._label_for_paragraph_advance(paragraph)

    def _load_numbering(self, document) -> None:
        try:
            numbering_part = document.part.numbering_part
        except Exception:
            return
        root = numbering_part.element
        for abstract in root.findall(qn("w:abstractNum")):
            abstract_id = int(abstract.get(qn("w:abstractNumId"), "0") or 0)
            levels: dict[int, NumberingLevelDef] = {}
            for lvl in abstract.findall(qn("w:lvl")):
                levels[int(lvl.get(qn("w:ilvl"), "0") or 0)] = self._parse_level(lvl)
            self._abstract_levels[abstract_id] = levels

        for num in root.findall(qn("w:num")):
            num_id = int(num.get(qn("w:numId"), "0") or 0)
            abstract_ref = num.find(qn("w:abstractNumId"))
            if abstract_ref is not None:
                self._num_to_abstract[num_id] = int(abstract_ref.get(qn("w:val"), "0") or 0)
            overrides: dict[int, NumberingLevelDef] = {}
            for override in num.findall(qn("w:lvlOverride")):
                ilvl = int(override.get(qn("w:ilvl"), "0") or 0)
                lvl_el = override.find(qn("w:lvl"))
                if lvl_el is not None:
                    overrides[ilvl] = self._parse_level(lvl_el, default_ilvl=ilvl)
                else:
                    start_override = override.find(qn("w:startOverride"))
                    if start_override is not None:
                        base = self._resolved_level(num_id, ilvl)
                        overrides[ilvl] = NumberingLevelDef(
                            ilvl=ilvl,
                            num_fmt=base.num_fmt,
                            lvl_text=base.lvl_text,
                            start=int(start_override.get(qn("w:val"), str(base.start)) or base.start),
                            is_lgl=base.is_lgl,
                        )
            if overrides:
                self._num_level_overrides[num_id] = overrides

    def _parse_level(self, lvl, *, default_ilvl: int | None = None) -> NumberingLevelDef:
        ilvl = int(lvl.get(qn("w:ilvl"), str(default_ilvl if default_ilvl is not None else 0)) or 0)
        num_fmt_el = lvl.find(qn("w:numFmt"))
        lvl_text_el = lvl.find(qn("w:lvlText"))
        start_el = lvl.find(qn("w:start"))
        is_lgl_el = lvl.find(qn("w:isLgl"))
        num_fmt = num_fmt_el.get(qn("w:val"), "decimal") if num_fmt_el is not None else "decimal"
        lvl_text = lvl_text_el.get(qn("w:val"), f"%{ilvl + 1}") if lvl_text_el is not None else f"%{ilvl + 1}"
        start = int(start_el.get(qn("w:val"), "1") or 1) if start_el is not None else 1
        is_lgl = is_lgl_el is not None and (is_lgl_el.get(qn("w:val"), "0") or "0") not in {"0", "false"}
        return NumberingLevelDef(ilvl=ilvl, num_fmt=num_fmt, lvl_text=lvl_text, start=start, is_lgl=is_lgl)

    def _load_styles(self, document) -> None:
        try:
            styles_part = document.part.styles_part
        except Exception:
            return
        if styles_part is None:
            return
        for style in styles_part.element.findall(qn("w:style")):
            style_id = str(style.get(qn("w:styleId")) or "")
            if not style_id:
                continue
            based_on = style.find(qn("w:basedOn"))
            if based_on is not None:
                parent = str(based_on.get(qn("w:val")) or "").strip()
                if parent:
                    self._style_based_on[style_id] = parent
            p_pr = style.find(qn("w:pPr"))
            if p_pr is None:
                continue
            num_pr = p_pr.find(qn("w:numPr"))
            if num_pr is None:
                continue
            parsed = self._parse_numpr(num_pr)
            if parsed is not None:
                self._style_numpr[style_id] = parsed

    def _parse_numpr(self, num_pr) -> tuple[int, int] | None:
        num_id_el = num_pr.find(qn("w:numId"))
        if num_id_el is None:
            return None
        num_id = int(num_id_el.get(qn("w:val"), "0") or 0)
        if num_id == 0:
            return None
        ilvl_el = num_pr.find(qn("w:ilvl"))
        ilvl = int(ilvl_el.get(qn("w:val"), "0") or 0) if ilvl_el is not None else 0
        return num_id, ilvl

    def effective_numpr(self, paragraph) -> tuple[int, int] | None:
        p_pr = paragraph._p.pPr
        if p_pr is not None:
            num_pr = p_pr.find(qn("w:numPr"))
            if num_pr is not None:
                parsed = self._parse_numpr(num_pr)
                if parsed is not None:
                    return parsed

        style = getattr(paragraph, "style", None)
        style_id = getattr(style, "style_id", None) if style is not None else None
        visited: set[str] = set()
        while style_id and style_id not in visited:
            visited.add(style_id)
            if style_id in self._style_numpr:
                return self._style_numpr[style_id]
            style_id = self._style_based_on.get(style_id)
        return None

    def _resolved_level(self, num_id: int, ilvl: int) -> NumberingLevelDef:
        override = self._num_level_overrides.get(num_id, {}).get(ilvl)
        if override is not None:
            return override
        abstract_id = self._num_to_abstract.get(num_id)
        if abstract_id is None:
            return NumberingLevelDef(ilvl=ilvl, num_fmt="decimal", lvl_text=f"%{ilvl + 1}", start=1)
        levels = self._abstract_levels.get(abstract_id, {})
        return levels.get(ilvl) or NumberingLevelDef(ilvl=ilvl, num_fmt="decimal", lvl_text=f"%{ilvl + 1}", start=1)

    def _level_start(self, num_id: int, ilvl: int) -> int:
        return self._resolved_level(num_id, ilvl).start

    def _advance_and_format(self, num_id: int, ilvl: int) -> str:
        counters = self._counters.setdefault(num_id, [0] * 9)
        initialized = self._counter_initialized.setdefault(num_id, [False] * 9)

        for level in range(ilvl):
            if not initialized[level]:
                counters[level] = self._level_start(num_id, level)
                initialized[level] = True

        if not initialized[ilvl]:
            counters[ilvl] = self._level_start(num_id, ilvl)
            initialized[ilvl] = True
        else:
            counters[ilvl] += 1

        for deeper in range(ilvl + 1, 9):
            counters[deeper] = 0
            initialized[deeper] = False

        level_def = self._resolved_level(num_id, ilvl)
        formatted = [
            _format_counter(
                counters[level],
                self._resolved_level(num_id, level).num_fmt,
                is_lgl=self._resolved_level(num_id, level).is_lgl,
            )
            for level in range(ilvl + 1)
        ]
        label = level_def.lvl_text
        for index, value in enumerate(formatted, start=1):
            label = label.replace(f"%{index}", value)
        label = re.sub(r"%\d+", "", label)
        return label.strip()

    def labels_for_document(self, document) -> list[tuple[str, str, str]]:
        """Return (paragraph_id, label, text) tuples for validation."""
        from docx.text.paragraph import Paragraph

        results: list[tuple[str, str, str]] = []
        paragraph_number = 0
        for child in document.element.body:
            if child.tag == qn("w:tbl"):
                self.consume_table_numbering(child, document)
                continue
            if child.tag != qn("w:p"):
                continue
            paragraph_number += 1
            paragraph = Paragraph(child, document)
            text = str(paragraph.text or "").strip()
            if not text:
                continue
            label = self.label_for_paragraph(paragraph)
            results.append((f"p-{paragraph_number}", label, text))
        return results


def text_has_leading_number(text: str) -> bool:
    return bool(re.match(r"^\s*\d+(?:\.\d+)*\s+", str(text or "")))


def validate_numbering_against_source(source_path: Path, preview_path: Path) -> list[dict[str, Any]]:
    """Compare numbering labels between source and preview DOCX files."""
    from docx import Document

    source_doc = Document(str(source_path))
    preview_doc = Document(str(preview_path))
    source_labels = DocxNumberingResolver(source_doc).labels_for_document(source_doc)
    preview_labels = DocxNumberingResolver(preview_doc).labels_for_document(preview_doc)
    preview_by_id = {paragraph_id: label for paragraph_id, label, _ in preview_labels}
    mismatches: list[dict[str, Any]] = []
    for paragraph_id, label, text in source_labels:
        if not label:
            continue
        preview_label = preview_by_id.get(paragraph_id, "")
        if preview_label != label:
            mismatches.append(
                {
                    "paragraph_id": paragraph_id,
                    "text": text[:120],
                    "expected": label,
                    "actual": preview_label,
                }
            )
    return mismatches
