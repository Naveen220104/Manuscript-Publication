"""Render a NEW review PDF from PdfDocumentModel with automatic reflow.

Visual target: clean left-aligned serif document with blue italic Item headings
and measure/description/timeFrame field rows — similar to structured protocol PDFs.
"""
from __future__ import annotations

import logging
import re
import time
from pathlib import Path

from rewrite_engine.pdf_review.model import PdfBlock, PdfDocumentModel

logger = logging.getLogger(__name__)

_ITEM_RE = re.compile(r"^_?\s*Item\s+(\d+)\s*_?\s*$", re.IGNORECASE)
_FIELD_RE = re.compile(
    r"^(measure|description|time\s*frame|timeframe|acceptance\s*criteria|method|responsibility)\s*:\s*(.*)$",
    re.IGNORECASE,
)
# Soft blue similar to the reference protocol PDF
_ITEM_BLUE = (0.10, 0.28, 0.62)


def render_model_to_pdf(model: PdfDocumentModel, output_path: str | Path) -> Path:
    """Create a fresh PDF. Content reflows; no in-place coordinate patching."""
    t_all = time.perf_counter()
    try:
        from reportlab.lib import colors
        from reportlab.lib.enums import TA_LEFT
        from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
        from reportlab.platypus import (
            Image,
            KeepInFrame,
            KeepTogether,
            ListFlowable,
            ListItem,
            Paragraph,
            SimpleDocTemplate,
            Spacer,
            Table,
            TableStyle,
        )
    except ImportError as exc:
        raise RuntimeError(
            "reportlab is required for the PDF review pipeline. Install reportlab>=4.0.0."
        ) from exc

    font_ms = (time.perf_counter() - t_all) * 1000.0
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)

    page_width = float(model.page_width or 612.0)
    page_height = float(model.page_height or 792.0)
    # Match typical protocol margins from the reference layout
    left = max(54.0, float(model.margin_left or 72.0))
    right = max(54.0, float(model.margin_right or 54.0))
    top = max(48.0, float(model.margin_top or 56.0))
    bottom = max(48.0, float(model.margin_bottom or 56.0))

    doc = SimpleDocTemplate(
        str(out),
        pagesize=(page_width, page_height),
        leftMargin=left,
        rightMargin=right,
        topMargin=top,
        bottomMargin=bottom,
        title="Rewrite Review",
    )

    item_blue = colors.Color(*_ITEM_BLUE)
    styles = getSampleStyleSheet()

    body = ParagraphStyle(
        "ReviewBody",
        parent=styles["Normal"],
        fontName="Times-Roman",
        fontSize=11,
        leading=15,
        alignment=TA_LEFT,
        spaceAfter=8,
        spaceBefore=0,
        textColor=colors.black,
    )
    item_title = ParagraphStyle(
        "ItemTitle",
        parent=styles["Normal"],
        fontName="Times-Italic",
        fontSize=12.5,
        leading=16,
        alignment=TA_LEFT,
        spaceBefore=14,
        spaceAfter=6,
        textColor=item_blue,
    )
    section_heading = ParagraphStyle(
        "SectionHeading",
        parent=styles["Heading2"],
        fontName="Times-Bold",
        fontSize=13,
        leading=17,
        alignment=TA_LEFT,
        spaceBefore=16,
        spaceAfter=8,
        textColor=colors.black,
    )
    field_style = ParagraphStyle(
        "FieldRow",
        parent=styles["Normal"],
        fontName="Times-Roman",
        fontSize=11,
        leading=15,
        alignment=TA_LEFT,
        spaceAfter=3,
        spaceBefore=0,
        leftIndent=0,
        textColor=colors.black,
    )
    list_style = ParagraphStyle(
        "ReviewList",
        parent=body,
        leftIndent=14,
        spaceAfter=3,
        alignment=TA_LEFT,
    )
    cell_style = ParagraphStyle(
        "ReviewCell",
        parent=body,
        fontSize=10,
        leading=13,
        spaceAfter=0,
        spaceBefore=0,
        alignment=TA_LEFT,
    )

    usable_width = page_width - left - right
    story: list = []
    list_buffer: list = []
    item_group: list = []
    image_ms = 0.0
    t_layout = time.perf_counter()

    def flush_list() -> None:
        nonlocal list_buffer
        if not list_buffer:
            return
        story.append(
            ListFlowable(
                list_buffer,
                bulletType="bullet",
                start="•",
                leftIndent=18,
                spaceBefore=2,
                spaceAfter=8,
            )
        )
        list_buffer = []

    def flush_item_group() -> None:
        nonlocal item_group
        if not item_group:
            return
        # Keep Item title + fields together so page breaks land between items
        story.append(KeepTogether(item_group + [Spacer(1, 8)]))
        item_group = []

    def append_flowable(flow, *, in_item: bool = False) -> None:
        if in_item:
            item_group.append(flow)
        else:
            flush_item_group()
            story.append(flow)

    for block in model.blocks:
        kind = _block_kind(block)
        text = str(block.text or "").strip()

        if block.block_type == "image":
            flush_list()
            flush_item_group()
            image_path = Path(block.image_path)
            if image_path.is_file():
                t_img = time.perf_counter()
                try:
                    width = min(usable_width, float(block.image_width or usable_width) or usable_width)
                    height = float(block.image_height or 0.0)
                    if height > 0 and block.image_width > 0:
                        height = width * (height / float(block.image_width))
                    else:
                        height = width * 0.4
                    height = min(height, page_height * 0.45)
                    story.append(
                        KeepTogether(
                            [Spacer(1, 6), Image(str(image_path), width=width, height=height), Spacer(1, 8)]
                        )
                    )
                except Exception:
                    logger.debug("Could not place image %s", image_path)
                finally:
                    image_ms += (time.perf_counter() - t_img) * 1000.0
            continue

        if block.block_type == "table":
            flush_list()
            flush_item_group()
            frame_height = max(120.0, page_height - top - bottom - 24.0)
            flows = _table_flowable(
                block,
                usable_width,
                cell_style,
                colors,
                Table,
                TableStyle,
                Paragraph,
                KeepInFrame,
                max_height=frame_height,
            )
            if flows:
                story.append(Spacer(1, 6))
                for flow in flows:
                    story.append(flow)
                story.append(Spacer(1, 10))
            continue

        if not text and block.block_type not in {"heading"}:
            continue

        if kind == "item_title":
            flush_list()
            flush_item_group()
            display = _normalize_item_title(text)
            item_group.append(Paragraph(_escape(display), item_title))
            continue

        if kind == "field":
            flush_list()
            label, value = _split_field(text)
            html = f"<font name='Times-Roman'>{_escape(label)}: {_escape(value)}</font>"
            append_flowable(Paragraph(html, field_style), in_item=bool(item_group))
            continue

        if block.block_type == "heading" or kind == "heading":
            flush_list()
            flush_item_group()
            story.append(Paragraph(_escape(text), section_heading))
            continue

        if block.block_type == "list_item":
            flush_item_group()
            label = str(block.number_label or "").strip()
            body_text = text
            if label and body_text.startswith(label):
                body_text = body_text[len(label) :].strip()
            display = f"<b>{_escape(label)}</b> {_escape(body_text)}" if label else _escape(body_text)
            list_buffer.append(ListItem(Paragraph(display, list_style), leftIndent=8, value="•"))
            continue

        # Ordinary paragraph — if an item group is open, treat as continuation field body
        flush_list()
        if item_group:
            append_flowable(Paragraph(_escape(text), field_style), in_item=True)
        else:
            story.append(Paragraph(_escape(text), body))

    flush_list()
    flush_item_group()
    if not story:
        story.append(Paragraph("Review document is empty.", body))

    layout_ms = (time.perf_counter() - t_layout) * 1000.0
    header = str(model.header_text or "").strip()
    footer = str(model.footer_text or "").strip()

    def _draw_header_footer(canvas, _doc) -> None:
        canvas.saveState()
        canvas.setFont("Times-Roman", 8)
        canvas.setFillColor(colors.Color(0.35, 0.35, 0.35))
        if header:
            canvas.drawString(left, page_height - 30, header[:110])
        page_label = f"{canvas.getPageNumber()}"
        footer_line = f"{footer}    {page_label}".strip() if footer else page_label
        canvas.drawRightString(page_width - right, 28, footer_line[:120])
        canvas.restoreState()

    t_build = time.perf_counter()
    doc.build(story, onFirstPage=_draw_header_footer, onLaterPages=_draw_header_footer)
    build_ms = (time.perf_counter() - t_build) * 1000.0
    save_ms = 0.0  # reportlab writes during build
    logger.info(
        "Rendered PDF review to %s (%s bytes) font_ms=%.1f layout_ms=%.1f image_ms=%.1f "
        "pdf_build_ms=%.1f total_ms=%.1f",
        out,
        out.stat().st_size if out.is_file() else 0,
        font_ms,
        layout_ms,
        image_ms,
        build_ms,
        (time.perf_counter() - t_all) * 1000.0,
    )
    return out


def _block_kind(block: PdfBlock) -> str:
    meta_kind = str((block.meta or {}).get("kind") or "").strip().lower()
    if meta_kind:
        return meta_kind
    text = str(block.text or "").strip()
    if _ITEM_RE.match(text):
        return "item_title"
    if _FIELD_RE.match(text):
        return "field"
    if block.block_type == "heading":
        return "heading"
    return block.block_type


def _normalize_item_title(text: str) -> str:
    match = _ITEM_RE.match(text.strip())
    if match:
        return f"Item {match.group(1)}"
    return text.strip().strip("_").strip()


def _split_field(text: str) -> tuple[str, str]:
    match = _FIELD_RE.match(text.strip())
    if not match:
        return text, ""
    label = re.sub(r"\s+", " ", match.group(1)).strip()
    # Canonical casing used in the reference PDF
    canon = {
        "measure": "measure",
        "description": "description",
        "time frame": "timeFrame",
        "timeframe": "timeFrame",
        "acceptance criteria": "acceptanceCriteria",
        "method": "method",
        "responsibility": "responsibility",
    }
    key = label.lower()
    label = canon.get(key, label)
    value = (match.group(2) or "").strip()
    return label, value


def _escape(value: str) -> str:
    text = str(value or "")
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _table_flowable(
    block: PdfBlock,
    usable_width: float,
    cell_style,
    colors,
    Table,
    TableStyle,
    Paragraph,
    KeepInFrame=None,
    *,
    max_height: float = 700.0,
) -> list:
    rows = block.table_rows or []
    if not rows:
        return []
    col_count = max(len(row) for row in rows)
    if col_count <= 0:
        return []

    # Very wide extracted grids (forms/signature matrices) collapse poorly;
    # keep the densest columns and continue as a structured table.
    if col_count > 6:
        keep = min(4, col_count)
        rows = [list(row[:keep]) for row in rows]
        rows = [r for r in rows if any((c.text if c else "").strip() for c in r)]
        col_count = keep
        if not rows:
            return []

    data = []
    for row in rows:
        cells = []
        for index in range(col_count):
            cell = row[index] if index < len(row) else None
            raw = str(cell.text if cell else "")
            # Cap extreme cells so a single stamp/OCR dump cannot blow the page.
            if len(raw) > 1800:
                raw = raw[:1800].rstrip() + "…"
            text = _escape(raw)
            cells.append(Paragraph(text or " ", cell_style))
        data.append(cells)
    # Weight columns by average text length so definition tables keep a narrow
    # label column and a wider body column (matches typical SOP layouts).
    weights = [0.0] * col_count
    for row in rows:
        for index in range(col_count):
            cell = row[index] if index < len(row) else None
            weights[index] += len(str(cell.text if cell else ""))
    total = sum(weights) or float(col_count)
    col_widths = []
    for weight in weights:
        share = max(0.12, weight / total)
        col_widths.append(usable_width * share)
    width_sum = sum(col_widths) or 1.0
    col_widths = [w * usable_width / width_sum for w in col_widths]

    # Split very tall tables across pages by row chunks so one matrix cannot
    # exceed the frame height.
    max_rows = 18 if col_count <= 3 else 12
    chunks: list = []
    for start in range(0, len(data), max_rows):
        chunk = Table(data[start : start + max_rows], colWidths=col_widths, hAlign="LEFT", repeatRows=0)
        chunk.setStyle(
            TableStyle(
                [
                    ("GRID", (0, 0), (-1, -1), 0.4, colors.Color(0.55, 0.55, 0.55)),
                    ("BOX", (0, 0), (-1, -1), 0.7, colors.Color(0.35, 0.35, 0.35)),
                    ("VALIGN", (0, 0), (-1, -1), "TOP"),
                    ("LEFTPADDING", (0, 0), (-1, -1), 6),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 6),
                    ("TOPPADDING", (0, 0), (-1, -1), 5),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
                    ("BACKGROUND", (0, 0), (0, -1), colors.Color(0.96, 0.96, 0.97)),
                ]
            )
        )
        if KeepInFrame is not None:
            chunks.append(
                KeepInFrame(
                    usable_width,
                    max(80.0, max_height),
                    [chunk],
                    mode="shrink",
                    hAlign="LEFT",
                    fakeWidth=False,
                )
            )
        else:
            chunks.append(chunk)
    return chunks
