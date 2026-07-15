"""DOCX → Word-fidelity HTML preview for the rewrite workspace."""
from __future__ import annotations

import logging
import re
from pathlib import Path

from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml.ns import qn
from docx.text.paragraph import Paragraph
from docx.table import Table

from xml.sax.saxutils import escape

from rewrite_engine.docx_numbering import DocxNumberingResolver, text_has_leading_number
from rewrite_engine.content_blocks import heading_level_from_entry

logger = logging.getLogger(__name__)

_CONTENT_TYPE_EXT = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/jpg": "jpg",
    "image/gif": "gif",
    "image/bmp": "bmp",
    "image/tiff": "tiff",
}


class PreviewMediaResolver:
    """Write DOCX embedded images to disk and serve via URL (keeps HTML small)."""

    def __init__(self, media_dir: Path, url_prefix: str) -> None:
        self.media_dir = Path(media_dir)
        self.url_prefix = str(url_prefix or "").rstrip("/")
        self.media_dir.mkdir(parents=True, exist_ok=True)

    def __call__(self, document, embed_id: str) -> str:
        image_part = document.part.related_parts[embed_id]
        content_type = str(getattr(image_part, "content_type", "") or "image/png")
        extension = _CONTENT_TYPE_EXT.get(content_type.lower(), "png")
        filename = f"{embed_id}.{extension}"
        target = self.media_dir / filename
        if not target.is_file():
            target.write_bytes(image_part.blob)
        return f"{self.url_prefix}/{filename}"


_STYLE_CLASS_MAP = {
    "heading 1": "heading1",
    "heading 2": "heading2",
    "heading 3": "heading3",
    "heading 4": "heading4",
    "heading 5": "heading5",
    "heading 6": "heading6",
    "normal": "normal",
    "caption": "caption",
    "list paragraph": "list-paragraph",
    "table text": "table-text",
    "toc heading": "toc-heading",
    "toc 1": "toc1",
    "toc 2": "toc2",
    "toc 3": "toc3",
}


_PAGE_BREAK_MARKER = "<!--PAGE_BREAK-->"


def _paragraph_has_page_break_before(paragraph) -> bool:
    p_pr = paragraph._p.pPr
    if p_pr is None:
        return False
    page_break = p_pr.find(qn("w:pageBreakBefore"))
    if page_break is None:
        return False
    value = str(page_break.get(qn("w:val")) or "").strip().lower()
    return value not in {"0", "false", "off"}


def _run_has_page_break(run) -> bool:
    for child in run._element:
        if child.tag == qn("w:br") and child.get(qn("w:type")) == "page":
            return True
    return False


def _style_class(style_name: str) -> str:
    return _STYLE_CLASS_MAP.get(str(style_name or "").strip().lower(), "style-custom")


def _alignment_name(alignment) -> str:
    mapping = {
        WD_ALIGN_PARAGRAPH.LEFT: "left",
        WD_ALIGN_PARAGRAPH.CENTER: "center",
        WD_ALIGN_PARAGRAPH.RIGHT: "right",
        WD_ALIGN_PARAGRAPH.JUSTIFY: "justify",
    }
    return mapping.get(alignment, "left")


def _paragraph_format_css(paragraph) -> str:
    pf = paragraph.paragraph_format
    styles: list[str] = []
    if pf.left_indent is not None:
        styles.append(f"margin-left:{pf.left_indent.pt:.2f}pt")
    if pf.right_indent is not None:
        styles.append(f"margin-right:{pf.right_indent.pt:.2f}pt")
    if pf.first_line_indent is not None:
        styles.append(f"text-indent:{pf.first_line_indent.pt:.2f}pt")
    if pf.space_before is not None:
        styles.append(f"margin-top:{pf.space_before.pt:.2f}pt")
    if pf.space_after is not None:
        styles.append(f"margin-bottom:{pf.space_after.pt:.2f}pt")
    if pf.line_spacing is not None:
        try:
            if pf.line_spacing_rule is not None:
                styles.append(f"line-height:{float(pf.line_spacing):.2f}")
        except Exception:
            pass
    alignment = _alignment_name(paragraph.alignment)
    if alignment != "left":
        styles.append(f"text-align:{alignment}")
    return ";".join(styles)


def _theme_color_hex(document_part, theme_name: str) -> str | None:
    """Best-effort map of OOXML themeColor names to RGB hex from theme1.xml."""
    name = str(theme_name or "").strip().lower()
    if not name or document_part is None:
        return None
    fallback = {
        "dk1": "000000",
        "lt1": "FFFFFF",
        "dk2": "1F4E79",
        "lt2": "EEECE1",
        "accent1": "2E75B6",
        "accent2": "ED7D31",
        "accent3": "A9D08E",
        "accent4": "FFC000",
        "accent5": "5B9BD5",
        "accent6": "70AD47",
        "hlink": "0563C1",
        "folhlink": "954F72",
        "tx1": "000000",
        "bg1": "FFFFFF",
        "tx2": "1F4E79",
        "bg2": "EEECE1",
    }
    try:
        theme_part = None
        rels = getattr(document_part, "rels", None)
        if rels is None and hasattr(document_part, "part"):
            rels = getattr(document_part.part, "rels", None)
        if rels:
            for rel in rels.values():
                target = str(getattr(rel, "target_ref", "") or "")
                if "theme" in target.lower():
                    theme_part = rel.target_part
                    break
        if theme_part is None:
            return fallback.get(name)
        root = theme_part.element
        scheme = root.find(".//{http://schemas.openxmlformats.org/drawingml/2006/main}clrScheme")
        if scheme is None:
            return fallback.get(name)
        aliases = {
            "tx1": "dk1",
            "bg1": "lt1",
            "tx2": "dk2",
            "bg2": "lt2",
        }
        slot = aliases.get(name, name)
        node = scheme.find(f"{{http://schemas.openxmlformats.org/drawingml/2006/main}}{slot}")
        if node is None:
            return fallback.get(name)
        srgb = node.find("{http://schemas.openxmlformats.org/drawingml/2006/main}srgbClr")
        if srgb is not None and srgb.get("val"):
            return str(srgb.get("val")).upper()
        sys = node.find("{http://schemas.openxmlformats.org/drawingml/2006/main}sysClr")
        if sys is not None and sys.get("lastClr"):
            return str(sys.get("lastClr")).upper()
    except Exception:
        logger.debug("theme color resolve failed for %s", theme_name, exc_info=True)
    return fallback.get(name)


def _color_hex_from_rpr(r_pr, document_part) -> str | None:
    if r_pr is None:
        return None
    color_el = r_pr.find(qn("w:color"))
    if color_el is None:
        return None
    val = str(color_el.get(qn("w:val")) or "").strip()
    if val and val.lower() not in {"auto", "none"}:
        return val.upper()
    theme = str(color_el.get(qn("w:themeColor")) or "").strip()
    if theme:
        return _theme_color_hex(document_part, theme)
    return None


def _run_color_hex(run) -> str | None:
    font = run.font
    try:
        if font.color is not None and font.color.rgb is not None:
            return str(font.color.rgb)
    except Exception:
        pass
    r_pr = run._element.find(qn("w:rPr"))
    return _color_hex_from_rpr(r_pr, getattr(run, "part", None))


def _paragraph_style_rpr_chain(paragraph):
    """Yield style ``w:rPr`` elements from the paragraph style and its bases."""
    style = getattr(paragraph, "style", None)
    seen: set[int] = set()
    while style is not None and id(style) not in seen:
        seen.add(id(style))
        element = getattr(style, "element", None)
        if element is not None:
            r_pr = element.find(qn("w:rPr"))
            if r_pr is not None:
                yield r_pr
        style = getattr(style, "base_style", None)


def _paragraph_style_color_hex(paragraph) -> str | None:
    """Color from the paragraph's style definition (e.g. template Heading blue)."""
    document_part = getattr(getattr(paragraph, "part", None), "part", None) or getattr(
        paragraph, "part", None
    )
    for r_pr in _paragraph_style_rpr_chain(paragraph):
        color = _color_hex_from_rpr(r_pr, document_part)
        if color:
            return color
    return None


def _run_is_superscript(run) -> bool:
    try:
        if run.font.superscript:
            return True
    except Exception:
        pass
    r_pr = run._element.find(qn("w:rPr"))
    if r_pr is None:
        return False
    vert = r_pr.find(qn("w:vertAlign"))
    return vert is not None and str(vert.get(qn("w:val")) or "").lower() == "superscript"


def _run_is_subscript(run) -> bool:
    try:
        if run.font.subscript:
            return True
    except Exception:
        pass
    r_pr = run._element.find(qn("w:rPr"))
    if r_pr is None:
        return False
    vert = r_pr.find(qn("w:vertAlign"))
    return vert is not None and str(vert.get(qn("w:val")) or "").lower() == "subscript"


def _run_css(run, *, fallback_color: str | None = None) -> str:
    styles: list[str] = []
    font = run.font
    if font.name:
        safe_name = str(font.name).replace("'", "")
        styles.append(f"font-family:'{safe_name}'")
    if font.size is not None:
        styles.append(f"font-size:{font.size.pt:.2f}pt")
    color = _run_color_hex(run) or fallback_color
    if color:
        styles.append(f"color:#{color.lstrip('#')}")
    return ";".join(styles)


def _wrap_run(text: str, run, *, fallback_color: str | None = None) -> str:
    if not text:
        return ""
    escaped = escape(text)
    css = _run_css(run, fallback_color=fallback_color)
    if css:
        escaped = f'<span style="{css}">{escaped}</span>'
    if run.bold:
        escaped = f"<strong>{escaped}</strong>"
    if run.italic:
        escaped = f"<em>{escaped}</em>"
    if run.underline:
        escaped = f"<u>{escaped}</u>"
    if _run_is_superscript(run):
        escaped = f"<sup>{escaped}</sup>"
    elif _run_is_subscript(run):
        escaped = f"<sub>{escaped}</sub>"
    return escaped


def _twips_to_pt(value: str | int | float | None) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value) / 20.0
    except (TypeError, ValueError):
        return None


def _emu_to_pt(value: str | int | float | None) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value) / 12700.0
    except (TypeError, ValueError):
        return None


def _image_extent_style(paragraph) -> str:
    """Preserve drawn image size from OOXML wp:extent (no stretch/resize)."""
    extents = paragraph._element.xpath(".//wp:extent")
    if not extents:
        extents = paragraph._element.xpath(".//*[local-name()='extent']")
    if not extents:
        return ""
    extent = extents[0]
    width = _emu_to_pt(extent.get("cx"))
    height = _emu_to_pt(extent.get("cy"))
    styles: list[str] = []
    if width and width > 0:
        styles.append(f"width:{width:.2f}pt")
    if height and height > 0:
        styles.append(f"height:{height:.2f}pt")
    styles.append("max-width:none")
    styles.append("object-fit:fill")
    return ";".join(styles)


def _image_src(document, paragraph, media_resolver) -> str:
    blips = paragraph._element.xpath(".//a:blip")
    if not blips:
        return ""
    embed = blips[0].get(qn("r:embed"))
    if not embed:
        return ""
    if media_resolver:
        try:
            resolved = media_resolver(document, embed)
            if resolved:
                return resolved
        except Exception as exc:
            logger.debug("Preview media resolver failed for %s: %s", embed, exc)
    try:
        image_part = document.part.related_parts[embed]
        blob = image_part.blob
        if len(blob) <= 80_000:
            content_type = getattr(image_part, "content_type", "image/png")
            import base64

            encoded = base64.b64encode(blob).decode("ascii")
            return f"data:{content_type};base64,{encoded}"
    except Exception:
        pass
    return ""


_AUTHOR_AFFILIATION_MARK = re.compile(r"(\d+(?:,\d+)*(?:[‡†*]+)?)")


def _looks_like_centered_author_line(paragraph, text: str) -> bool:
    """True for centered title-page author rows (names + affiliation markers)."""
    value = str(text or "").strip()
    if not value or re.match(r"^\d+\s+", value):
        return False
    alignment = _alignment_name(paragraph.alignment)
    if alignment != "center":
        return False
    # Manuscript/template author lines attach markers directly after names.
    return bool(re.search(r"[A-Za-z][A-Za-z .\-']*\d", value) or "‡" in value or "†" in value)


def _html_escape_with_affiliation_superscripts(text: str) -> str:
    """Escape text and wrap affiliation index runs in <sup> (template visual)."""
    parts = _AUTHOR_AFFILIATION_MARK.split(str(text or ""))
    out: list[str] = []
    for part in parts:
        if not part:
            continue
        if re.fullmatch(r"\d+(?:,\d+)*(?:[‡†*]+)?", part):
            out.append(f"<sup>{escape(part)}</sup>")
        else:
            out.append(escape(part))
    return "".join(out)


def _paragraph_inner_html(document, paragraph, media_resolver) -> str:
    image_src = _image_src(document, paragraph, media_resolver)
    if image_src:
        size_css = _image_extent_style(paragraph)
        style_attr = f' style="{size_css}"' if size_css else ""
        return (
            f'<img class="docx-image" src="{image_src}" alt="" loading="eager" '
            f'decoding="async"{style_attr} />'
        )
    # Inherit colors from paragraph styles (template Heading 1/2 blues, etc.).
    style_color = _paragraph_style_color_hex(paragraph)
    chunks: list[str] = []
    for run in paragraph.runs:
        if _run_has_page_break(run):
            chunks.append(_PAGE_BREAK_MARKER)
        run_text = run.text or ""
        if not run_text:
            continue
        if _run_is_superscript(run) or _run_is_subscript(run):
            chunks.append(_wrap_run(run_text, run, fallback_color=style_color))
            continue
        if _looks_like_centered_author_line(paragraph, paragraph.text or ""):
            # Flat author text still shows markers as superscripts like the template.
            css = _run_css(run, fallback_color=style_color)
            body = _html_escape_with_affiliation_superscripts(run_text)
            if css:
                body = f'<span style="{css}">{body}</span>'
            if run.bold:
                body = f"<strong>{body}</strong>"
            if run.italic:
                body = f"<em>{body}</em>"
            chunks.append(body)
            continue
        chunks.append(_wrap_run(run_text, run, fallback_color=style_color))
    if not chunks and paragraph.text:
        raw = paragraph.text
        if _looks_like_centered_author_line(paragraph, raw):
            body = _html_escape_with_affiliation_superscripts(raw)
        else:
            body = escape(raw)
        if style_color:
            body = f'<span style="color:#{style_color.lstrip("#")}">{body}</span>'
        chunks.append(body)
    return "".join(chunks)


def _paragraph_heading_level(paragraph) -> int:
    """Heading level from Word style/outline only — numbered Normal body text stays level 0."""
    style_name = paragraph.style.name if paragraph.style is not None else "Normal"
    outline_level = None
    p_pr = paragraph._p.pPr
    if p_pr is not None:
        outline = p_pr.find(qn("w:outlineLvl"))
        if outline is not None:
            value = outline.get(qn("w:val"))
            if value is not None:
                try:
                    outline_level = int(value)
                except (TypeError, ValueError):
                    outline_level = None
    return heading_level_from_entry(
        {
            "style_name": style_name,
            "outline_level": outline_level,
        }
    )


def _paragraph_to_html(
    document,
    paragraph: Paragraph,
    paragraph_number: int,
    numbering: DocxNumberingResolver,
    *,
    highlight: bool = False,
    media_resolver=None,
) -> str:
    style_name = paragraph.style.name if paragraph.style is not None else "Normal"
    heading_level = _paragraph_heading_level(paragraph)
    style_class = _style_class(style_name) if heading_level == 0 else f"heading{heading_level}"
    paragraph_id = f"p-{paragraph_number}"
    css = _paragraph_format_css(paragraph)
    classes = ["paragraph", style_class]
    if heading_level > 0:
        classes.append("docx-heading")
    if highlight:
        classes.append("preview-changed")
    number_label = numbering.label_for_paragraph(paragraph)
    content = _paragraph_inner_html(document, paragraph, media_resolver)
    if not content.strip() and not number_label:
        return ""
    if number_label and not text_has_leading_number(paragraph.text):
        number_html = f'<span class="number">{escape(number_label)}</span>'
        content_html = f'<span class="content">{content}</span>'
        inner = f'<div class="paragraph-columns">{number_html}{content_html}</div>'
    else:
        inner = f'<span class="content">{content}</span>'
    style_attr = f' style="{css}"' if css else ""
    tag = f"h{heading_level}" if heading_level > 0 else "div"
    return (
        f'<{tag} class="{" ".join(classes)}" data-paragraph-id="{paragraph_id}"{style_attr}>'
        f"{inner}</{tag}>"
    )


def _table_numbering_labels(table_element, document, numbering: DocxNumberingResolver) -> dict[int, str]:
    labels: dict[int, str] = {}
    seen: set[int] = set()
    for paragraph_element in table_element.iter(qn("w:p")):
        element_id = id(paragraph_element)
        if element_id in seen:
            continue
        seen.add(element_id)
        labels[element_id] = numbering.label_for_paragraph(Paragraph(paragraph_element, document))
    return labels


def _border_css_from_element(border_el) -> str | None:
    if border_el is None:
        return None
    val = str(border_el.get(qn("w:val")) or "").strip().lower()
    if val in {"", "nil", "none"}:
        return "none"
    size = border_el.get(qn("w:sz"))
    # OOXML border size is in eighths of a point.
    try:
        width_pt = max(0.5, float(size) / 8.0) if size is not None else 0.75
    except (TypeError, ValueError):
        width_pt = 0.75
    color = str(border_el.get(qn("w:color")) or "000000").strip()
    if not color or color.lower() == "auto":
        color = "000000"
    style = "dashed" if val in {"dashed", "dash", "dashsmallgap"} else "dotted" if val == "dotted" else "solid"
    return f"{width_pt:.2f}pt {style} #{color}"


def _table_borders_map(table) -> dict[str, str]:
    result: dict[str, str] = {}
    tbl_pr = table._tbl.tblPr
    if tbl_pr is None:
        return result
    borders = tbl_pr.find(qn("w:tblBorders"))
    if borders is None:
        return result
    for side in ("top", "left", "bottom", "right", "insideH", "insideV"):
        css = _border_css_from_element(borders.find(qn(f"w:{side}")))
        if css:
            result[side] = css
    return result


def _cell_border_css(cell, table_borders: dict[str, str], *, row_idx: int, col_idx: int, row_count: int, col_count: int) -> str:
    tc_pr = cell._tc.tcPr
    cell_borders = tc_pr.find(qn("w:tcBorders")) if tc_pr is not None else None
    styles: list[str] = []
    mapping = {
        "top": ("top", row_idx == 0, "insideH"),
        "right": ("right", col_idx == col_count - 1, "insideV"),
        "bottom": ("bottom", row_idx == row_count - 1, "insideH"),
        "left": ("left", col_idx == 0, "insideV"),
    }
    for css_side, (edge, is_outer, inner_key) in mapping.items():
        css = None
        if cell_borders is not None:
            css = _border_css_from_element(cell_borders.find(qn(f"w:{edge}")))
        if css is None:
            if is_outer:
                css = table_borders.get(edge) or table_borders.get(inner_key) or "0.75pt solid #000000"
            else:
                css = table_borders.get(inner_key) or table_borders.get(edge) or "0.75pt solid #000000"
        styles.append(f"border-{css_side}:{css}")
    return ";".join(styles)


def _cell_vertical_align_css(cell) -> str:
    tc_pr = cell._tc.tcPr
    if tc_pr is None:
        return "top"
    v_align = tc_pr.find(qn("w:vAlign"))
    if v_align is None:
        return "top"
    value = str(v_align.get(qn("w:val")) or "top").strip().lower()
    if value in {"center", "middle"}:
        return "middle"
    if value == "bottom":
        return "bottom"
    return "top"


def _cell_grid_span(cell) -> int:
    tc_pr = cell._tc.tcPr
    if tc_pr is None:
        return 1
    span = tc_pr.find(qn("w:gridSpan"))
    if span is None:
        return 1
    try:
        return max(1, int(span.get(qn("w:val")) or "1"))
    except (TypeError, ValueError):
        return 1


def _cell_vmerge_state(cell) -> str | None:
    tc_pr = cell._tc.tcPr
    if tc_pr is None:
        return None
    vmerge = tc_pr.find(qn("w:vMerge"))
    if vmerge is None:
        return None
    value = str(vmerge.get(qn("w:val")) or "continue").strip().lower()
    return "restart" if value in {"restart", "revisions"} else "continue"


def _cell_width_pt(cell) -> float | None:
    tc_pr = cell._tc.tcPr
    if tc_pr is None:
        return None
    width = tc_pr.find(qn("w:tcW"))
    if width is None:
        return None
    return _twips_to_pt(width.get(qn("w:w")))


def _table_grid_col_widths_pt(table) -> list[float]:
    tbl = table._tbl
    grid = tbl.tblGrid
    if grid is None:
        return []
    widths: list[float] = []
    cols = list(getattr(grid, "gridCol_lst", None) or [])
    if not cols:
        cols = list(grid.findall(qn("w:gridCol")))
    for col in cols:
        pt = _twips_to_pt(col.get(qn("w:w")))
        if pt and pt > 0:
            widths.append(pt)
    return widths


def _table_preferred_width_pt(table) -> float | None:
    tbl_pr = table._tbl.tblPr
    if tbl_pr is None:
        return None
    width = tbl_pr.find(qn("w:tblW"))
    if width is None:
        return None
    w_type = str(width.get(qn("w:type")) or "").strip().lower()
    if w_type == "pct":
        return None
    return _twips_to_pt(width.get(qn("w:w")))


def _unique_row_cells(row) -> list:
    seen: set[int] = set()
    cells = []
    for cell in row.cells:
        key = id(cell._tc)
        if key in seen:
            continue
        seen.add(key)
        cells.append(cell)
    return cells


def _compute_rowspan_map(table) -> dict[tuple[int, int], int]:
    """Map (row_idx, logical_col) -> rowspan for vMerge restarts."""
    rows = list(table.rows)
    # Build per-row list of (cell, start_col, span)
    logical: list[list[tuple[object, int, int]]] = []
    for row in rows:
        cursor = 0
        row_cells: list[tuple[object, int, int]] = []
        for cell in _unique_row_cells(row):
            span = _cell_grid_span(cell)
            row_cells.append((cell, cursor, span))
            cursor += span
        logical.append(row_cells)

    rowspan: dict[tuple[int, int], int] = {}
    for r_idx, row_cells in enumerate(logical):
        for cell, start_col, span in row_cells:
            state = _cell_vmerge_state(cell)
            if state == "continue":
                continue
            if state != "restart" and state is not None:
                continue
            if state is None:
                rowspan[(r_idx, start_col)] = 1
                continue
            count = 1
            for look in range(r_idx + 1, len(logical)):
                match = next((item for item in logical[look] if item[1] == start_col), None)
                if not match:
                    break
                if _cell_vmerge_state(match[0]) != "continue":
                    break
                count += 1
            rowspan[(r_idx, start_col)] = count
    return rowspan


def _table_to_html(document, table: Table, table_index: int, numbering: DocxNumberingResolver, media_resolver=None) -> str:
    labels = _table_numbering_labels(table._element, document, numbering)
    table_borders = _table_borders_map(table)
    col_widths = _table_grid_col_widths_pt(table)
    preferred_width = _table_preferred_width_pt(table)
    rowspan_map = _compute_rowspan_map(table)
    rows = list(table.rows)
    row_count = len(rows)
    col_count = max((sum(_cell_grid_span(cell) for cell in _unique_row_cells(row)) for row in rows), default=0)

    colgroup = ""
    if col_widths:
        cols = "".join(f'<col style="width:{width:.2f}pt" />' for width in col_widths)
        colgroup = f"<colgroup>{cols}</colgroup>"

    table_styles = ["border-collapse:collapse", "table-layout:fixed"]
    if preferred_width and preferred_width > 0:
        table_styles.append(f"width:{preferred_width:.2f}pt")
    elif col_widths:
        table_styles.append(f"width:{sum(col_widths):.2f}pt")
    else:
        table_styles.append("width:100%")

    rows_html: list[str] = []
    for row_idx, row in enumerate(rows):
        cells_html: list[str] = []
        logical_col = 0
        for cell in _unique_row_cells(row):
            span = _cell_grid_span(cell)
            vstate = _cell_vmerge_state(cell)
            if vstate == "continue":
                logical_col += span
                continue
            cell_parts: list[str] = []
            seen_elements: set[int] = set()
            for paragraph in cell.paragraphs:
                element_id = id(paragraph._p)
                if element_id in seen_elements:
                    continue
                seen_elements.add(element_id)
                fragment = _paragraph_inner_html(document, paragraph, media_resolver)
                number_label = labels.get(element_id, "")
                p_css = _paragraph_format_css(paragraph)
                style_attr = f' style="{p_css}"' if p_css else ""
                if not fragment.strip() and not number_label:
                    continue
                if number_label and not text_has_leading_number(paragraph.text):
                    inner = (
                        f'<div class="paragraph-columns">'
                        f'<span class="number">{escape(number_label)}</span>'
                        f'<span class="content">{fragment}</span>'
                        f"</div>"
                    )
                else:
                    inner = f'<span class="content">{fragment}</span>'
                cell_parts.append(f'<div class="table-paragraph"{style_attr}>{inner}</div>')
            if not cell_parts:
                cell_parts.append('<div class="table-paragraph"><span class="content"><br></span></div>')

            attrs: list[str] = []
            if span > 1:
                attrs.append(f'colspan="{span}"')
            row_span = rowspan_map.get((row_idx, logical_col), 1)
            if row_span > 1:
                attrs.append(f'rowspan="{row_span}"')
            td_styles = [
                _cell_border_css(
                    cell,
                    table_borders,
                    row_idx=row_idx,
                    col_idx=logical_col,
                    row_count=row_count,
                    col_count=max(col_count, 1),
                ),
                f"vertical-align:{_cell_vertical_align_css(cell)}",
                "word-wrap:break-word",
                "overflow-wrap:anywhere",
            ]
            width_pt = _cell_width_pt(cell)
            if width_pt and width_pt > 0:
                td_styles.append(f"width:{width_pt:.2f}pt")
            elif col_widths and logical_col < len(col_widths):
                span_width = sum(col_widths[logical_col : logical_col + span])
                if span_width > 0:
                    td_styles.append(f"width:{span_width:.2f}pt")
            attrs.append(f'style="{";".join(td_styles)}"')
            cells_html.append(f"<td {' '.join(attrs)}>{''.join(cell_parts)}</td>")
            logical_col += span
        rows_html.append(f"<tr>{''.join(cells_html)}</tr>")

    return (
        f'<table class="word-table" data-table-index="{table_index}" '
        f'style="{";".join(table_styles)}">{colgroup}<tbody>{"".join(rows_html)}</tbody></table>'
    )


def _document_page_css(document) -> str:
    """Derive page width/height/margins from the final sectPr when available."""
    body = document.element.body
    sect_pr = None
    for child in reversed(list(body)):
        if child.tag == qn("w:sectPr"):
            sect_pr = child
            break
        if child.tag == qn("w:p"):
            p_pr = child.find(qn("w:pPr"))
            if p_pr is not None:
                found = p_pr.find(qn("w:sectPr"))
                if found is not None:
                    sect_pr = found
                    break
    width_pt = 612.0  # Letter
    height_pt = 792.0
    margin = {"top": 72.0, "right": 72.0, "bottom": 72.0, "left": 72.0}
    if sect_pr is not None:
        pg_sz = sect_pr.find(qn("w:pgSz"))
        if pg_sz is not None:
            w = _twips_to_pt(pg_sz.get(qn("w:w")))
            h = _twips_to_pt(pg_sz.get(qn("w:h")))
            if w:
                width_pt = w
            if h:
                height_pt = h
        pg_mar = sect_pr.find(qn("w:pgMar"))
        if pg_mar is not None:
            for side in ("top", "right", "bottom", "left"):
                value = _twips_to_pt(pg_mar.get(qn(f"w:{side}")))
                if value is not None:
                    margin[side] = value
    return (
        f"--word-page-width:{width_pt:.2f}pt;"
        f"--word-page-min-height:{height_pt:.2f}pt;"
        f"--word-page-padding:{margin['top']:.2f}pt {margin['right']:.2f}pt "
        f"{margin['bottom']:.2f}pt {margin['left']:.2f}pt;"
    )


def _iter_body_blocks(document):
    body = document.element.body
    paragraph_number = 0
    table_index = 0
    for child in body:
        if child.tag == qn("w:p"):
            paragraph_number += 1
            yield "paragraph", paragraph_number, Paragraph(child, document)
        elif child.tag == qn("w:tbl"):
            table_index += 1
            # Keep paragraph numbering aligned with document_reader / section ranges
            # (table cell paragraphs consume ids even though they render inside <table>).
            table_para_count = len(list(child.iter(qn("w:p"))))
            yield "table", table_index, Table(child, document)
            paragraph_number += table_para_count


class DocxHtmlPreviewRenderer:
    def __init__(self, docx_path: Path, *, media_resolver=None) -> None:
        from docx import Document

        self.docx_path = Path(docx_path)
        self.document = Document(str(self.docx_path))
        self.numbering = DocxNumberingResolver(self.document)
        self.media_resolver = media_resolver
        self._block_index: dict[str, str] = {}
        self._table_index: dict[str, str] = {}

    def render_full(self) -> str:
        parts: list[str] = ['<div class="page">']
        for block_type, index, block in _iter_body_blocks(self.document):
            if block_type == "paragraph":
                if _paragraph_has_page_break_before(block):
                    parts.append(_PAGE_BREAK_MARKER)
                html_block = _paragraph_to_html(
                    self.document,
                    block,
                    index,
                    self.numbering,
                    media_resolver=self.media_resolver,
                )
                if html_block:
                    parts.append(html_block)
                    self._block_index[f"p-{index}"] = html_block
            else:
                html_block = _table_to_html(
                    self.document,
                    block,
                    index,
                    self.numbering,
                    media_resolver=self.media_resolver,
                )
                parts.append(html_block)
                self._table_index[f"table-{index}"] = html_block
        parts.append("</div>")
        return "".join(parts)

    def render_full_paginated(self) -> str:
        flow_parts: list[str] = []
        for block_type, index, block in _iter_body_blocks(self.document):
            if block_type == "paragraph":
                if _paragraph_has_page_break_before(block):
                    flow_parts.append(_PAGE_BREAK_MARKER)
                html_block = _paragraph_to_html(
                    self.document,
                    block,
                    index,
                    self.numbering,
                    media_resolver=self.media_resolver,
                )
                if html_block:
                    flow_parts.append(html_block)
                    self._block_index[f"p-{index}"] = html_block
            else:
                html_block = _table_to_html(
                    self.document,
                    block,
                    index,
                    self.numbering,
                    media_resolver=self.media_resolver,
                )
                flow_parts.append(html_block)
                self._table_index[f"table-{index}"] = html_block

        combined = "".join(flow_parts)
        page_chunks = [chunk.strip() for chunk in combined.split(_PAGE_BREAK_MARKER)]
        page_chunks = [chunk for chunk in page_chunks if chunk]
        if not page_chunks:
            page_chunks = ['<p class="paragraph normal">Document is empty.</p>']

        page_css = _document_page_css(self.document)
        sheets: list[str] = []
        for page_number, chunk in enumerate(page_chunks, start=1):
            sheets.append(
                f'<section class="word-page-sheet" data-page-number="{page_number}" style="{page_css}">'
                f'<div class="word-page-content">{chunk}</div>'
                f"</section>"
            )
        return (
            f'<div class="word-editor-document" data-word-editor="1" style="{page_css}">'
            f'{"".join(sheets)}</div>'
        )

    def render_fragments(self, paragraph_ids: list[str], *, highlight: bool = False) -> dict[str, str]:
        wanted = {str(item) for item in paragraph_ids if str(item).strip()}
        if not wanted:
            return {}
        fragments: dict[str, str] = {}
        for block_type, index, block in _iter_body_blocks(self.document):
            if block_type == "table":
                _table_numbering_labels(block._element, self.document, self.numbering)
                continue
            paragraph_id = f"p-{index}"
            if paragraph_id in wanted:
                fragments[paragraph_id] = _paragraph_to_html(
                    self.document,
                    block,
                    index,
                    self.numbering,
                    highlight=highlight,
                    media_resolver=self.media_resolver,
                )
            elif self.numbering.effective_numpr(block):
                self.numbering.label_for_paragraph(block)
        return fragments


def render_docx_preview_html(
    docx_path: Path,
    *,
    media_dir: Path | None = None,
    media_url_prefix: str | None = None,
) -> str:
    media_resolver = None
    if media_dir and media_url_prefix:
        media_resolver = PreviewMediaResolver(media_dir, media_url_prefix)
    renderer = DocxHtmlPreviewRenderer(docx_path, media_resolver=media_resolver)
    return renderer.render_full_paginated()


def render_docx_editor_document_html(
    docx_path: Path,
    *,
    media_dir: Path | None = None,
    media_url_prefix: str | None = None,
) -> str:
    """Full-document Word HTML for the middle-panel WYSIWYG editor."""
    return render_docx_preview_html(
        docx_path,
        media_dir=media_dir,
        media_url_prefix=media_url_prefix,
    )


def render_docx_preview_fragments(
    docx_path: Path,
    paragraph_ids: list[str],
    *,
    highlight: bool = False,
    media_dir: Path | None = None,
    media_url_prefix: str | None = None,
) -> dict[str, str]:
    media_resolver = None
    if media_dir and media_url_prefix:
        media_resolver = PreviewMediaResolver(media_dir, media_url_prefix)
    renderer = DocxHtmlPreviewRenderer(docx_path, media_resolver=media_resolver)
    return renderer.render_fragments(paragraph_ids, highlight=highlight)


def _paragraph_id_number(paragraph_id: str) -> int:
    raw = str(paragraph_id or "").strip()
    match = re.match(r"^p-(\d+)$", raw, flags=re.IGNORECASE)
    if not match:
        return 0
    try:
        return int(match.group(1))
    except Exception:
        return 0


def _count_table_paragraphs(table_element) -> int:
    return len(list(table_element.iter(qn("w:p"))))


def render_docx_section_range_html(
    docx_path: Path,
    *,
    start_paragraph_id: str,
    end_paragraph_id: str | None = None,
    include_heading: bool = False,
    media_dir: Path | None = None,
    media_url_prefix: str | None = None,
) -> str:
    """Render Word-fidelity HTML for paragraphs in ``[start, end)`` document order.

    Paragraph numbering matches the DOCX reader (body + table cell paragraphs).
    Tables are emitted as full HTML tables whenever any of their paragraphs fall
    inside the requested range.
    """
    from docx import Document
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    start_n = _paragraph_id_number(start_paragraph_id)
    end_n = _paragraph_id_number(end_paragraph_id) if end_paragraph_id else 10**9
    if start_n <= 0:
        return ""
    if end_n <= start_n:
        end_n = 10**9

    media_resolver = None
    if media_dir and media_url_prefix:
        media_resolver = PreviewMediaResolver(media_dir, media_url_prefix)

    document = Document(str(docx_path))
    numbering = DocxNumberingResolver(document)
    parts: list[str] = ['<div class="word-section-page">']
    paragraph_number = 0
    table_index = 0

    for child in document.element.body:
        if child.tag == qn("w:p"):
            paragraph_number += 1
            in_range = start_n <= paragraph_number < end_n
            if paragraph_number == start_n and not include_heading:
                continue
            if not in_range:
                continue
            html_block = _paragraph_to_html(
                document,
                Paragraph(child, document),
                paragraph_number,
                numbering,
                media_resolver=media_resolver,
            )
            if html_block:
                parts.append(html_block)
            continue

        if child.tag != qn("w:tbl"):
            continue

        table_index += 1
        table_para_count = _count_table_paragraphs(child)
        table_start = paragraph_number + 1
        table_end = paragraph_number + table_para_count
        overlaps = table_end >= start_n and table_start < end_n
        paragraph_number = table_end
        if not overlaps:
            continue
        # Skip tables that only contain the section heading paragraph itself.
        if not include_heading and table_start == start_n and table_end == start_n:
            continue
        html_block = _table_to_html(
            document,
            Table(child, document),
            table_index,
            numbering,
            media_resolver=media_resolver,
        )
        if html_block:
            parts.append(html_block)

    parts.append("</div>")
    html = "".join(parts)
    if html.strip() in {"", '<div class="word-section-page"></div>'}:
        return ""
    return html
