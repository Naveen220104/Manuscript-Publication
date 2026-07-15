"""Structured document model for PDF review reflow."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Literal

BlockType = Literal["heading", "paragraph", "list_item", "table", "image", "spacer"]


@dataclass
class PdfTableCell:
    text: str = ""
    col_span: int = 1


@dataclass
class PdfBlock:
    block_id: str
    block_type: BlockType
    text: str = ""
    level: int = 0  # heading level 1–6; list nesting
    number_label: str = ""
    page_hint: int = 1
    font_name: str = "Helvetica"
    font_size: float = 11.0
    bold: bool = False
    image_path: str = ""
    image_width: float = 0.0
    image_height: float = 0.0
    table_rows: list[list[PdfTableCell]] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        return payload

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "PdfBlock":
        rows_raw = raw.get("table_rows") or []
        rows: list[list[PdfTableCell]] = []
        for row in rows_raw:
            cells: list[PdfTableCell] = []
            for cell in row or []:
                if isinstance(cell, dict):
                    cells.append(
                        PdfTableCell(
                            text=str(cell.get("text") or ""),
                            col_span=int(cell.get("col_span", 1) or 1),
                        )
                    )
                else:
                    cells.append(PdfTableCell(text=str(cell or "")))
            rows.append(cells)
        return cls(
            block_id=str(raw.get("block_id") or ""),
            block_type=str(raw.get("block_type") or "paragraph"),  # type: ignore[arg-type]
            text=str(raw.get("text") or ""),
            level=int(raw.get("level", 0) or 0),
            number_label=str(raw.get("number_label") or ""),
            page_hint=int(raw.get("page_hint", 1) or 1),
            font_name=str(raw.get("font_name") or "Helvetica"),
            font_size=float(raw.get("font_size", 11.0) or 11.0),
            bold=bool(raw.get("bold")),
            image_path=str(raw.get("image_path") or ""),
            image_width=float(raw.get("image_width", 0.0) or 0.0),
            image_height=float(raw.get("image_height", 0.0) or 0.0),
            table_rows=rows,
            meta=dict(raw.get("meta") or {}),
        )


@dataclass
class PdfDocumentModel:
    """Logical document used to reflow and re-render the review PDF."""

    source_path: str = ""
    page_width: float = 612.0
    page_height: float = 792.0
    margin_left: float = 54.0
    margin_right: float = 54.0
    margin_top: float = 54.0
    margin_bottom: float = 54.0
    header_text: str = ""
    footer_text: str = ""
    blocks: list[PdfBlock] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_path": self.source_path,
            "page_width": self.page_width,
            "page_height": self.page_height,
            "margin_left": self.margin_left,
            "margin_right": self.margin_right,
            "margin_top": self.margin_top,
            "margin_bottom": self.margin_bottom,
            "header_text": self.header_text,
            "footer_text": self.footer_text,
            "blocks": [block.to_dict() for block in self.blocks],
            "meta": dict(self.meta or {}),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "PdfDocumentModel":
        blocks = [PdfBlock.from_dict(item) for item in (raw.get("blocks") or [])]
        return cls(
            source_path=str(raw.get("source_path") or ""),
            page_width=float(raw.get("page_width", 612.0) or 612.0),
            page_height=float(raw.get("page_height", 792.0) or 792.0),
            margin_left=float(raw.get("margin_left", 54.0) or 54.0),
            margin_right=float(raw.get("margin_right", 54.0) or 54.0),
            margin_top=float(raw.get("margin_top", 54.0) or 54.0),
            margin_bottom=float(raw.get("margin_bottom", 54.0) or 54.0),
            header_text=str(raw.get("header_text") or ""),
            footer_text=str(raw.get("footer_text") or ""),
            blocks=blocks,
            meta=dict(raw.get("meta") or {}),
        )
