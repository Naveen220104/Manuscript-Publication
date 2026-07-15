"""Parse an uploaded PDF into a reflowable PdfDocumentModel."""
from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any

from rewrite_engine.pdf_review.model import PdfBlock, PdfDocumentModel, PdfTableCell

logger = logging.getLogger(__name__)

_LIST_RE = re.compile(
    r"^(?:(?:\(?[a-z]\)|\(?[ivxlcdm]+\)|\d+(?:\.\d+)*\.?|[a-z]\.|[A-Z]\.|[-•–])\s+)(.+)$",
    re.IGNORECASE,
)
_HEADING_RE = re.compile(r"^(\d+(?:\.\d+){0,4})\s*([A-Z].{0,120})$")
_ITEM_RE = re.compile(r"^_?\s*Item\s+(\d+)\s*_?\s*$", re.IGNORECASE)
_FIELD_RE = re.compile(
    r"^(measure|description|time\s*frame|timeframe|acceptance\s*criteria|method|responsibility)\s*:\s*(.*)$",
    re.IGNORECASE,
)
# Header/footer noise common in stamped corporate SOPs
_HEADER_NOISE_RE = re.compile(
    r"(global operating procedure|release pending|effective\s+global|"
    r"document\s*no\.?\s*:|version\s*no\.?\s*:|page\s+\d+\s*/\s*\d+|"
    r"confidential|uncontrolled\s+when\s+printed|"
    r"biocon\s+biologics|title\s*:)",
    re.IGNORECASE,
)
# Stamped date/time fragments like "6 3 : 5 3" or "2 0 2 /"
_STAMP_FRAGMENT_RE = re.compile(r"^[\d\s:./\-|]+$")
MODEL_VERSION = 4


def parse_pdf_to_model(pdf_path: str | Path, *, media_dir: str | Path | None = None) -> PdfDocumentModel:
    """Build a structured document model from PDF text/layout (no coordinate editing)."""
    path = Path(pdf_path)
    if not path.is_file():
        raise FileNotFoundError(f"PDF not found: {path}")

    try:
        import pdfplumber
    except ImportError as exc:
        raise RuntimeError("pdfplumber is required for the PDF review pipeline.") from exc

    media = Path(media_dir) if media_dir else path.parent / "pdf_review_media"
    media.mkdir(parents=True, exist_ok=True)

    blocks: list[PdfBlock] = []
    block_index = 0
    page_width = 612.0
    page_height = 792.0
    header_text = ""
    footer_text = ""

    with pdfplumber.open(str(path)) as pdf:
        if pdf.pages:
            first = pdf.pages[0]
            page_width = float(first.width or 612.0)
            page_height = float(first.height or 792.0)

        for page_number, page in enumerate(pdf.pages, start=1):
            page_blocks = _parse_page(page, page_number=page_number, media_dir=media, start_index=block_index)
            if page_number == 1 and page_blocks:
                top_band = _band_text(page, y0=0, y1=page.height * 0.08)
                bottom_band = _band_text(page, y0=page.height * 0.92, y1=page.height)
                if top_band and len(top_band) < 160:
                    header_text = top_band
                if bottom_band and len(bottom_band) < 160:
                    footer_text = bottom_band
            blocks.extend(page_blocks)
            block_index += len(page_blocks)

    blocks = _enrich_structural_kinds(blocks)
    blocks = _dedupe_header_noise(blocks, header_text=header_text, footer_text=footer_text)
    model = PdfDocumentModel(
        source_path=str(path.resolve()),
        page_width=page_width,
        page_height=page_height,
        margin_left=max(54.0, page_width * 0.09),
        margin_right=max(48.0, page_width * 0.07),
        margin_top=max(48.0, page_height * 0.07),
        margin_bottom=max(48.0, page_height * 0.07),
        header_text=header_text,
        footer_text=footer_text,
        blocks=blocks,
        meta={
            "parser": "pdfplumber",
            "model_version": MODEL_VERSION,
            "page_count": len(set(b.page_hint for b in blocks)) or 1,
        },
    )
    logger.info(
        "Parsed PDF review model from %s: blocks=%s pages≈%s",
        path.name,
        len(blocks),
        model.meta.get("page_count"),
    )
    return model


def _band_text(page, *, y0: float, y1: float) -> str:
    try:
        cropped = page.crop((0, y0, page.width, y1))
        return re.sub(r"\s+", " ", (cropped.extract_text() or "")).strip()
    except Exception:
        return ""


def _parse_page(page, *, page_number: int, media_dir: Path, start_index: int) -> list[PdfBlock]:
    """Extract page content in visual reading order (top → bottom)."""
    candidates: list[tuple[float, float, dict[str, Any]]] = []
    page_height = float(page.height or 792.0)
    # Corporate SOP stamps live in wide header/footer bands.
    header_cut = page_height * 0.11
    footer_cut = page_height * 0.90

    table_bboxes: list[tuple[float, float, float, float]] = []
    table_texts: set[str] = set()

    # Prefer find_tables() so we keep bbox for reading-order placement.
    found_tables = []
    try:
        found_tables = list(page.find_tables() or [])
    except Exception:
        found_tables = []

    if found_tables:
        for table in found_tables:
            try:
                raw_rows = table.extract() or []
                bbox = tuple(float(v) for v in (table.bbox or (0, 0, 0, 0)))
            except Exception:
                continue
            rows = _normalize_table_rows(raw_rows)
            if not rows:
                continue
            x0, top, x1, bottom = bbox if len(bbox) == 4 else (0.0, 0.0, 0.0, 0.0)
            table_bboxes.append((x0, top, x1, bottom))
            for row in rows:
                for cell in row:
                    if cell.text:
                        table_texts.add(cell.text.lower())
            candidates.append(
                (
                    top,
                    x0,
                    {
                        "block_type": "table",
                        "table_rows": rows,
                        "text": "\n".join(" | ".join(c.text for c in row) for row in rows),
                        "meta": {"y0": top, "x0": x0},
                    },
                )
            )
    else:
        try:
            extracted = page.extract_tables() or []
        except Exception:
            extracted = []
        for table_i, raw_rows in enumerate(extracted):
            rows = _normalize_table_rows(raw_rows)
            if not rows:
                continue
            for row in rows:
                for cell in row:
                    if cell.text:
                        table_texts.add(cell.text.lower())
            # No bbox — keep relative order with a synthetic y.
            top = 200.0 + table_i * 40.0
            candidates.append(
                (
                    top,
                    0.0,
                    {
                        "block_type": "table",
                        "table_rows": rows,
                        "text": "\n".join(" | ".join(c.text for c in row) for row in rows),
                        "meta": {"y0": top},
                    },
                )
            )

    # Content images only (skip logos / stamps in header/footer bands).
    for image_index, image in enumerate(page.images or [], start=1):
        top = float(image.get("top") or 0.0)
        bottom = float(image.get("bottom") or top)
        height = abs(bottom - top)
        if top < header_cut or bottom > footer_cut:
            continue
        if height < 28:
            continue
        saved = _save_page_image(page, image, media_dir, page_number, image_index)
        if not saved:
            continue
        x0 = float(image.get("x0") or 0.0)
        candidates.append(
            (
                top,
                x0,
                {
                    "block_type": "image",
                    "image_path": str(saved),
                    "image_width": float(image.get("width") or 0.0),
                    "image_height": float(image.get("height") or 0.0),
                    "text": "[Image]",
                    "meta": {"y0": top, "x0": x0},
                },
            )
        )

    # Free text outside tables, in reading order.
    for line in _extract_lines(page):
        text = str(line.get("text") or "").strip()
        if not text or len(text) < 3:
            continue
        top = float(line.get("top") or 0.0)
        if top < header_cut or top > footer_cut:
            continue
        if _STAMP_FRAGMENT_RE.match(text):
            continue
        if _HEADER_NOISE_RE.search(text) and len(text) < 220:
            continue
        if _text_covered_by_table(text, top, table_bboxes, table_texts):
            continue
        size = float(line.get("size") or 11.0)
        bold = bool(line.get("bold"))
        block_type, level, label, kind = _classify_line(text, size, bold)
        x0 = float(line.get("x0") or 0.0)
        payload: dict[str, Any] = {
            "block_type": block_type,
            "text": text,
            "level": level,
            "number_label": label,
            "font_size": size,
            "bold": bold or block_type == "heading",
            "meta": {"kind": kind, "y0": top, "x0": x0} if kind else {"y0": top, "x0": x0},
        }
        candidates.append((top, x0, payload))

    candidates.sort(key=lambda item: (item[0], item[1]))
    # Merge consecutive free-text lines into paragraphs (preserve tables/images).
    merged = _merge_adjacent_text(candidates)

    blocks: list[PdfBlock] = []
    for offset, payload in enumerate(merged, start=1):
        blocks.append(
            PdfBlock(
                block_id=f"pdf-b-{start_index + offset}",
                block_type=payload.get("block_type") or "paragraph",  # type: ignore[arg-type]
                text=str(payload.get("text") or ""),
                level=int(payload.get("level", 0) or 0),
                number_label=str(payload.get("number_label") or ""),
                page_hint=page_number,
                font_size=float(payload.get("font_size", 11.0) or 11.0),
                bold=bool(payload.get("bold")),
                image_path=str(payload.get("image_path") or ""),
                image_width=float(payload.get("image_width", 0.0) or 0.0),
                image_height=float(payload.get("image_height", 0.0) or 0.0),
                table_rows=list(payload.get("table_rows") or []),
                meta=dict(payload.get("meta") or {}),
            )
        )
    return blocks


def _normalize_table_rows(raw_rows: list[Any]) -> list[list[PdfTableCell]]:
    rows: list[list[PdfTableCell]] = []
    for row in raw_rows or []:
        cells = [PdfTableCell(text=re.sub(r"\s+", " ", str(cell or "")).strip()) for cell in (row or [])]
        if any(cell.text for cell in cells):
            rows.append(cells)
    return rows


def _text_covered_by_table(
    text: str,
    top: float,
    table_bboxes: list[tuple[float, float, float, float]],
    table_texts: set[str],
) -> bool:
    key = text.lower().strip()
    if key in table_texts:
        return True
    if any(key in t for t in table_texts if len(t) > 40) and len(key) < 200:
        return True
    for _x0, t_top, _x1, t_bottom in table_bboxes:
        if t_top - 2 <= top <= t_bottom + 2:
            return True
    return False


def _merge_adjacent_text(candidates: list[tuple[float, float, dict[str, Any]]]) -> list[dict[str, Any]]:
    """Join consecutive non-structural text lines into paragraphs."""
    merged: list[dict[str, Any]] = []
    buf: dict[str, Any] | None = None

    def flush() -> None:
        nonlocal buf
        if buf is not None:
            merged.append(buf)
            buf = None

    for _top, _x0, payload in candidates:
        btype = payload.get("block_type")
        if btype in {"table", "image"}:
            flush()
            merged.append(payload)
            continue
        kind = str((payload.get("meta") or {}).get("kind") or "")
        structural = kind in {"item_title", "field", "heading", "list_item"} or btype in {
            "heading",
            "list_item",
        }
        if structural:
            flush()
            merged.append(payload)
            continue
        text = str(payload.get("text") or "").strip()
        if not text:
            continue
        if buf is None:
            buf = dict(payload)
            continue
        # Same paragraph if close vertically and similar font.
        prev_y = float((buf.get("meta") or {}).get("y0") or 0.0)
        cur_y = float((payload.get("meta") or {}).get("y0") or 0.0)
        prev_size = float(buf.get("font_size") or 11.0)
        cur_size = float(payload.get("font_size") or 11.0)
        if abs(cur_y - prev_y) <= 18 and abs(cur_size - prev_size) <= 1.5:
            buf["text"] = f"{buf.get('text', '').strip()} {text}".strip()
            buf["meta"] = {**(buf.get("meta") or {}), "y0": prev_y}
        else:
            flush()
            buf = dict(payload)
    flush()
    return merged


def _extract_lines(page) -> list[dict[str, Any]]:
    """Group characters into visual lines with dominant font size."""
    chars = page.chars or []
    if not chars:
        text = (page.extract_text() or "").splitlines()
        return [{"text": line.strip(), "size": 11.0, "bold": False, "top": 0.0, "x0": 0.0} for line in text if line.strip()]

    buckets: dict[int, list[dict[str, Any]]] = {}
    for char in chars:
        top = int(round(float(char.get("top") or 0.0)))
        buckets.setdefault(top, []).append(char)

    lines: list[dict[str, Any]] = []
    for top in sorted(buckets.keys()):
        row = sorted(buckets[top], key=lambda c: float(c.get("x0") or 0.0))
        text = "".join(str(c.get("text") or "") for c in row).strip()
        if not text:
            continue
        sizes = [float(c.get("size") or 11.0) for c in row]
        fonts = [str(c.get("fontname") or "") for c in row]
        size = sum(sizes) / max(1, len(sizes))
        bold = any("bold" in f.lower() or "black" in f.lower() for f in fonts)
        x0 = float(row[0].get("x0") or 0.0) if row else 0.0
        lines.append({"text": text, "size": size, "bold": bold, "top": float(top), "x0": x0})
    return lines


def _classify_line(text: str, size: float, bold: bool) -> tuple[str, int, str, str]:
    if _ITEM_RE.match(text):
        return "heading", 3, "", "item_title"
    if _FIELD_RE.match(text):
        return "paragraph", 0, "", "field"

    heading_match = _HEADING_RE.match(text)
    if heading_match and (bold or size >= 12.5 or len(heading_match.group(1).split(".")) <= 3):
        depth = heading_match.group(1).count(".") + 1
        return "heading", min(6, max(1, depth)), heading_match.group(1), "heading"

    list_match = _LIST_RE.match(text)
    if list_match:
        parts = text.split(None, 1)
        label = parts[0] if parts else ""
        return "list_item", 1, label, "list_item"

    if bold and size >= 13 and len(text) < 120:
        return "heading", 2, "", "heading"
    return "paragraph", 0, "", "paragraph"


def _enrich_structural_kinds(blocks: list[PdfBlock]) -> list[PdfBlock]:
    """Ensure Item/field semantics are tagged even if earlier classification missed them."""
    for block in blocks:
        text = str(block.text or "").strip()
        if not text:
            continue
        if _ITEM_RE.match(text):
            block.block_type = "heading"
            block.meta = {**(block.meta or {}), "kind": "item_title"}
            block.bold = False
        elif _FIELD_RE.match(text):
            block.block_type = "paragraph"
            block.meta = {**(block.meta or {}), "kind": "field"}
    return blocks


def _dedupe_header_noise(
    blocks: list[PdfBlock],
    *,
    header_text: str,
    footer_text: str,
) -> list[PdfBlock]:
    """Drop repeated stamped header/footer paragraphs that pollute body flow."""
    noise_keys = {
        re.sub(r"\s+", " ", header_text).strip().lower(),
        re.sub(r"\s+", " ", footer_text).strip().lower(),
    }
    noise_keys.discard("")
    cleaned: list[PdfBlock] = []
    seen_noise = 0
    for block in blocks:
        if block.block_type in {"table", "image"}:
            cleaned.append(block)
            continue
        key = re.sub(r"\s+", " ", str(block.text or "")).strip().lower()
        if key in noise_keys or (_HEADER_NOISE_RE.search(key) and len(key) < 180):
            seen_noise += 1
            # Keep at most one short title-like noise line (cover page), drop repeats.
            if seen_noise > 1:
                continue
        cleaned.append(block)
    return cleaned


def _save_page_image(page, image: dict[str, Any], media_dir: Path, page_number: int, image_index: int) -> Path | None:
    try:
        x0 = float(image.get("x0") or 0.0)
        top = float(image.get("top") or 0.0)
        x1 = float(image.get("x1") or 0.0)
        bottom = float(image.get("bottom") or 0.0)
        if x1 <= x0 or bottom <= top:
            return None
        cropped = page.crop((x0, top, x1, bottom))
        pil = cropped.to_image(resolution=120).original
        out = media_dir / f"page{page_number}-img{image_index}.png"
        pil.save(out)
        return out if out.is_file() else None
    except Exception:
        return None
