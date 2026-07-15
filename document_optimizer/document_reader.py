from __future__ import annotations

import contextlib
import logging
import re
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any, Iterable, List
from xml.etree import ElementTree as ET
import zipfile

from content_filters import filter_entries_for_analysis

logger = logging.getLogger(__name__)

WORD_COM_PDF_TIMEOUT_SEC = 300
# Preview must stay interactive; prefer LibreOffice and cap Word attempts tightly.
PREVIEW_PDF_WORD_TIMEOUT_SEC = 90
LIBREOFFICE_PDF_TIMEOUT_SEC = 180

# Spire.Doc evaluation builds report a 20-page cap even when the document is longer.
SPIRE_EVAL_PAGE_LIMIT = 20


def _libreoffice_executable() -> str | None:
    for name in ("soffice", "libreoffice", "soffice.exe"):
        found = shutil.which(name)
        if found:
            return found
    if sys.platform == "win32":
        for candidate in (
            Path(r"C:\Program Files\LibreOffice\program\soffice.exe"),
            Path(r"C:\Program Files (x86)\LibreOffice\program\soffice.exe"),
        ):
            if candidate.is_file():
                return str(candidate)
    return None


def _pdf_page_count_from_path(path: Path) -> int:
    counts: list[int] = []
    try:
        import pdfplumber

        with pdfplumber.open(str(path)) as pdf:
            counts.append(len(pdf.pages))
    except Exception:
        pass
    try:
        from PyPDF2 import PdfReader

        counts.append(len(PdfReader(str(path)).pages))
    except Exception:
        pass
    return max(counts) if counts else 0


def _located_page_max(located_rows: List[dict] | None) -> int:
    if not located_rows:
        return 0
    pages = [
        int(item.get("page_number", 0) or 0)
        for item in located_rows
        if int(item.get("page_number", 0) or 0) > 0
    ]
    return max(pages) if pages else 0


def _docx_app_xml_page_count(path: Path) -> int:
    try:
        with zipfile.ZipFile(path) as archive:
            with archive.open("docProps/app.xml") as app_xml:
                root = ET.fromstring(app_xml.read())
        namespace = {"ep": "http://schemas.openxmlformats.org/officeDocument/2006/extended-properties"}
        pages_node = root.find("ep:Pages", namespace)
        if pages_node is not None and str(pages_node.text or "").strip().isdigit():
            return max(1, int(str(pages_node.text).strip()))
    except Exception:
        pass
    return 0


def _docx_page_count_via_spire(path: Path) -> int:
    try:
        from spire.doc import Document as SpireDocument
    except Exception:
        return 0

    doc = SpireDocument()
    try:
        doc.LoadFromFile(str(path))
        return max(1, int(doc.PageCount))
    except Exception:
        return 0
    finally:
        doc.Close()


def _docx_page_count_via_aspose(path: Path) -> int:
    try:
        import aspose.words as aw

        return max(1, int(aw.Document(str(path)).page_count))
    except Exception:
        return 0


def _accept_vendor_page_count(vendor_count: int, authoritative_count: int) -> bool:
    if vendor_count <= 0:
        return False
    if authoritative_count > vendor_count:
        return False
    return True


def _docx_xml_page_hint(path: Path) -> int:
    """Estimate page count from Word OOXML page-boundary markers."""
    try:
        with zipfile.ZipFile(path) as archive:
            document_xml = archive.read("word/document.xml").decode("utf-8", errors="ignore")
    except Exception:
        return 0

    explicit_breaks = len(re.findall(r'w:type="page"', document_xml))
    rendered_breaks = len(re.findall(r"w:lastRenderedPageBreak", document_xml))
    page_break_before = len(re.findall(r"w:pageBreakBefore", document_xml))
    hint = max(explicit_breaks + 1, rendered_breaks + 1, page_break_before + 1)
    return hint if hint > 1 else 0


def _spire_page_count_may_be_capped(path: Path, reported: int) -> bool:
    if reported != SPIRE_EVAL_PAGE_LIMIT:
        return False
    try:
        from spire.doc import Document as SpireDocument
    except Exception:
        return False

    doc = SpireDocument()
    try:
        doc.LoadFromFile(str(path))
        try:
            extra = doc.ExtractPages(SPIRE_EVAL_PAGE_LIMIT, 1)
            try:
                text = (extra.GetText() or "").strip()
            finally:
                extra.Close()
            if text:
                return True
        except Exception:
            return True
    except Exception:
        return False
    finally:
        doc.Close()
    return False


@dataclass
class TextLocation:
    page_number: int
    line_number: int
    paragraph_number: int
    text: str
    line_count: int = 1
    lines: list[str] | None = None
    style_name: str = ""
    is_heading: bool = False
    outline_level: int | None = None
    number_label: str = ""
    has_manual_page_break: bool = False
    is_blank_paragraph: bool = False
    gap_before: float = 0.0
    line_height: float = 0.0
    block_type: str = "text"
    image_path: str = ""
    image_caption: str = ""
    image_width: float = 0.0
    image_height: float = 0.0
    image_order: int = 0
    source_format: str = ""
    line_spacing_rule: str = ""
    line_spacing: float = 0.0
    line_spacing_pt: float = 0.0
    space_before: float = 0.0
    space_after: float = 0.0
    x0: float = 0.0
    x1: float = 0.0
    top: float = 0.0
    bottom: float = 0.0
    page_width: float = 0.0
    page_height: float = 0.0
    font_size: float = 0.0
    pdf_lines: list[dict[str, Any]] | None = None
    in_table: bool = False
    table_index: int = -1
    row_index: int = -1
    cell_index: int = -1

    def to_dict(self) -> dict:
        return asdict(self)


def read_document(
    file_path: str | Path,
    evidence_dir: str | Path | None = None,
    *,
    align_pages: bool = True,
) -> List[dict]:
    """Read a single DOCX or PDF and return text blocks with built-in locations.

    align_pages=False skips DOCX→PDF rendering used only for page-number alignment.
    Use that for interactive rewrite session start (much faster on large PDFs).
    """
    path = Path(file_path)
    if not path.exists():
        raise FileNotFoundError(f"Document not found: {path}")
    media_dir = Path(evidence_dir) if evidence_dir else None
    if media_dir is not None:
        media_dir.mkdir(parents=True, exist_ok=True)

    suffix = path.suffix.lower()
    if suffix == ".pdf":
        items = _read_pdf(path, media_dir=media_dir)
    elif suffix == ".docx":
        items = _read_docx(path, media_dir=media_dir, align_pages=align_pages)
    else:
        raise ValueError("Only .docx and .pdf files are supported.")

    entries = [item.to_dict() for item in items if item.text.strip() or item.has_manual_page_break or item.is_blank_paragraph]
    for entry in entries:
        entry["source_path"] = str(path.resolve())
    return filter_entries_for_analysis(entries)


def document_page_count(file_path: str | Path, located_rows: List[dict] | None = None) -> int:
    """Return the best available real page count for a PDF or DOCX."""
    path = Path(file_path)
    suffix = path.suffix.lower()
    candidates: list[int] = []

    located_max = _located_page_max(located_rows)
    if located_max:
        candidates.append(located_max)

    if suffix == ".pdf":
        pdf_count = _pdf_page_count_from_path(path)
        if pdf_count:
            candidates.append(pdf_count)
        return max(candidates) if candidates else 0

    if suffix == ".docx":
        libreoffice_count = _docx_page_count_via_libreoffice(path)
        if libreoffice_count:
            candidates.append(libreoffice_count)

        xml_hint = _docx_app_xml_page_count(path)
        ooxml_hint = _docx_xml_page_hint(path)
        authoritative = max(libreoffice_count, xml_hint, ooxml_hint, located_max)

        spire_count = _docx_page_count_via_spire(path)
        if spire_count and not (
            spire_count == SPIRE_EVAL_PAGE_LIMIT
            and (_spire_page_count_may_be_capped(path, spire_count) or authoritative > SPIRE_EVAL_PAGE_LIMIT)
        ):
            if _accept_vendor_page_count(spire_count, authoritative):
                candidates.append(spire_count)

        aspose_count = _docx_page_count_via_aspose(path)
        if _accept_vendor_page_count(aspose_count, authoritative):
            candidates.append(aspose_count)

        if xml_hint:
            candidates.append(xml_hint)
        if ooxml_hint:
            candidates.append(ooxml_hint)

        if candidates:
            return max(candidates)

    rows = located_rows or read_document(path)
    pages = [int(item.get("page_number", 1) or 1) for item in rows]
    if pages:
        candidates.append(max(pages))
    return max(candidates) if candidates else 0


def _docx_page_count_via_libreoffice(path: Path) -> int:
    pdf_path = _convert_docx_to_pdf(path, prefer_speed=True)
    if pdf_path is None:
        return 0
    temp_dir = pdf_path.parent
    try:
        return _pdf_page_count_from_path(pdf_path)
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


def document_line_count(file_path: str | Path, located_rows: List[dict] | None = None) -> int:
    """Return the best available document line count for a PDF or DOCX."""
    path = Path(file_path)
    suffix = path.suffix.lower()

    if suffix == ".docx":
        rendered_line_count = _rendered_docx_line_count_via_aspose(path)
        if rendered_line_count > 0:
            return rendered_line_count

    rows = located_rows or read_document(path)
    return sum(max(1, int(item.get("line_count", 1) or 1)) for item in rows)


def _read_pdf(path: Path, media_dir: Path | None = None) -> List[TextLocation]:
    try:
        import pdfplumber
    except Exception as exc:
        raise RuntimeError(
            "PDF support requires the 'pdfplumber' package. "
            "Install dependencies in the same environment running the backend:\n"
            r".\.venv\Scripts\python.exe -m pip install -r requirements.txt"
        ) from exc

    locations: List[TextLocation] = []
    paragraph_number = 0

    with pdfplumber.open(str(path)) as pdf:
        for page_index, page in enumerate(pdf.pages, start=1):
            page_blocks = _pdf_page_blocks(page, page_index, media_dir=media_dir, pdf_path=path)
            paragraph_number = _append_page_blocks(locations, page_index, paragraph_number, page_blocks)

    return _strip_noisy_appendix_figure_headings(_demote_in_summary_abstract_labels(locations))


def _read_docx(path: Path, media_dir: Path | None = None, *, align_pages: bool = True) -> List[TextLocation]:
    logical_locations = _read_docx_via_python_docx(path, media_dir=media_dir)
    if not align_pages:
        return logical_locations
    # Prefer LibreOffice rendering (full page count). Spire evaluation builds cap at 20 pages.
    rendered_pages = _read_docx_rendered_pages_via_libreoffice(path)
    if not rendered_pages:
        rendered_pages = _read_docx_rendered_pages_via_spire(path)
    if rendered_pages:
        return _align_docx_locations(logical_locations, rendered_pages)

    # Fall back to PDF extraction so page numbers match the rendered document length.
    pdf_path = _convert_docx_to_pdf(path, prefer_speed=True)
    if pdf_path is not None:
        try:
            pdf_locations = _read_pdf(pdf_path, media_dir=media_dir)
            if pdf_locations:
                for item in pdf_locations:
                    item.source_format = "docx"
                return pdf_locations
        finally:
            with contextlib.suppress(Exception):
                shutil.rmtree(pdf_path.parent, ignore_errors=True)

    return logical_locations


def _read_docx_rendered_pages_via_spire(path: Path) -> list[list[tuple[int, str]]]:
    try:
        from spire.doc import Document as SpireDocument
    except Exception:
        return []

    doc = SpireDocument()
    rendered_pages: list[list[tuple[int, str]]] = []

    try:
        doc.LoadFromFile(str(path))
        for page_index in range(1, int(doc.PageCount) + 1):
            page_doc = doc.ExtractPages(page_index - 1, 1)
            try:
                raw_text = page_doc.GetText() or ""
            finally:
                page_doc.Close()
            rendered_pages.append(_spire_page_lines(raw_text))
    finally:
        doc.Close()

    return rendered_pages


def _read_docx_rendered_pages_via_libreoffice(path: Path) -> list[list[tuple[int, str]]]:
    pdf_path = _convert_docx_to_pdf(path, prefer_speed=True)
    if pdf_path is None:
        return []

    rendered_pages: list[list[tuple[int, str]]] = []
    temp_dir = pdf_path.parent
    try:
        import pdfplumber

        with pdfplumber.open(str(pdf_path)) as pdf:
            for page in pdf.pages:
                rendered_pages.append(
                    [
                        (index, line["text"])
                        for index, line in enumerate(_pdf_page_lines(page), start=1)
                        if str(line.get("text", "") or "").strip()
                    ]
                )
        return rendered_pages
    except Exception:
        return []
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


def _kill_orphaned_word_export() -> None:
    """Log stuck Word exports; do not force-kill WINWORD (may close the user's docs)."""
    if sys.platform != "win32":
        return
    logger.warning(
        "Word PDF export timed out; leaving WINWORD running. Preview will use LibreOffice next time."
    )


def _convert_docx_to_pdf_via_word_com(path: Path, *, timeout_sec: int | None = None) -> Path | None:
    """Export DOCX to PDF via Microsoft Word COM (best fidelity for complex annexures)."""
    if sys.platform != "win32":
        return None
    timeout = int(timeout_sec if timeout_sec is not None else WORD_COM_PDF_TIMEOUT_SEC)
    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(_convert_docx_to_pdf_via_word_com_impl, path)
        try:
            return future.result(timeout=timeout)
        except FuturesTimeoutError:
            logger.warning("Word COM PDF export timed out after %ss for %s", timeout, path)
            _kill_orphaned_word_export()
            return None


def _convert_docx_to_pdf_via_word_com_impl(path: Path) -> Path | None:
    if sys.platform != "win32":
        return None
    try:
        import win32com.client  # type: ignore
    except Exception:
        return None

    temp_dir = Path(tempfile.mkdtemp(prefix="docx-word-com-pdf-"))
    pdf_path = temp_dir / f"{path.stem}.pdf"
    work_copy = temp_dir / f"{path.stem}.docx"
    word = None
    doc = None
    try:
        shutil.copy2(path, work_copy)
        word = win32com.client.Dispatch("Word.Application")
        word.Visible = False
        word.DisplayAlerts = 0
        doc = word.Documents.Open(str(work_copy.resolve()), ReadOnly=True)
        # 17 = wdExportFormatPDF
        doc.ExportAsFixedFormat(str(pdf_path.resolve()), ExportFormat=17)
    except Exception:
        shutil.rmtree(temp_dir, ignore_errors=True)
        return None
    finally:
        with contextlib.suppress(Exception):
            if doc is not None:
                doc.Close(False)
        with contextlib.suppress(Exception):
            if word is not None:
                word.Quit()

    if pdf_path.is_file() and pdf_path.stat().st_size > 0:
        return pdf_path
    shutil.rmtree(temp_dir, ignore_errors=True)
    return None


def _convert_docx_to_pdf_via_word(path: Path, *, timeout_sec: int | None = None) -> Path | None:
    if sys.platform != "win32":
        return None
    try:
        from docx2pdf import convert
    except ImportError:
        return None

    timeout = int(timeout_sec if timeout_sec is not None else WORD_COM_PDF_TIMEOUT_SEC)

    def _run() -> Path | None:
        temp_dir = Path(tempfile.mkdtemp(prefix="docx-word-pdf-"))
        pdf_path = temp_dir / f"{path.stem}.pdf"
        try:
            convert(str(path), str(pdf_path))
        except Exception:
            shutil.rmtree(temp_dir, ignore_errors=True)
            return None
        if pdf_path.is_file():
            return pdf_path
        shutil.rmtree(temp_dir, ignore_errors=True)
        return None

    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(_run)
        try:
            return future.result(timeout=timeout)
        except FuturesTimeoutError:
            logger.warning("docx2pdf export timed out after %ss for %s", timeout, path)
            _kill_orphaned_word_export()
            return None


def preview_pdf_is_usable(pdf_path: Path, source_pdf_path: Path | None = None) -> bool:
    """Reject PDF previews that are mostly blank or far longer than the source.

    Samples a few pages instead of scanning every page so large (100+ page)
    documents stay fast during rewrite workspace open.
    """
    if not pdf_path.is_file() or pdf_path.stat().st_size < 1024:
        return False
    try:
        import pdfplumber
    except Exception:
        return True

    try:
        with pdfplumber.open(pdf_path) as document:
            pages = document.pages
            if not pages:
                return False
            page_count = len(pages)
            sample_indexes = sorted(
                {
                    0,
                    page_count // 2,
                    max(0, page_count - 1),
                    min(page_count - 1, 2),
                    min(page_count - 1, max(1, page_count // 4)),
                }
            )
            text_lengths = [len((pages[index].extract_text() or "").strip()) for index in sample_indexes]
            if sum(text_lengths) < 80 and page_count <= 3:
                return False
            if sum(text_lengths) < 40 and page_count > 3:
                # Large docs may be image-heavy; accept if file size looks real.
                return pdf_path.stat().st_size > 50_000
            if source_pdf_path and source_pdf_path.suffix.lower() == ".pdf" and source_pdf_path.is_file():
                with pdfplumber.open(source_pdf_path) as source_document:
                    if page_count > max(6, len(source_document.pages) * 2):
                        return False
        return True
    except Exception:
        return pdf_path.is_file() and pdf_path.stat().st_size > 1024


def _convert_docx_to_pdf(path: Path, *, prefer_speed: bool = False) -> Path | None:
    """Convert DOCX→PDF.

    prefer_speed=True (rewrite Review panel): LibreOffice first — much faster on large
    PDF→DOCX working files than Word COM, which can hang for many minutes.
    prefer_speed=False: Word first for highest fidelity (exports).
    """
    import time

    started = time.perf_counter()
    converted: Path | None = None
    method = "none"
    if prefer_speed:
        converted = _convert_docx_to_pdf_via_libreoffice(path)
        if converted:
            method = "libreoffice"
        elif sys.platform == "win32":
            converted = _convert_docx_to_pdf_via_word_com(path, timeout_sec=PREVIEW_PDF_WORD_TIMEOUT_SEC)
            if converted:
                method = "word_com"
            else:
                converted = _convert_docx_to_pdf_via_word(path, timeout_sec=PREVIEW_PDF_WORD_TIMEOUT_SEC)
                if converted:
                    method = "docx2pdf"
    elif sys.platform == "win32":
        converted = _convert_docx_to_pdf_via_word_com(path)
        if converted:
            method = "word_com"
        else:
            converted = _convert_docx_to_pdf_via_word(path)
            if converted:
                method = "docx2pdf"
            else:
                converted = _convert_docx_to_pdf_via_libreoffice(path)
                if converted:
                    method = "libreoffice"
    else:
        converted = _convert_docx_to_pdf_via_libreoffice(path)
        if converted:
            method = "libreoffice"
    elapsed = time.perf_counter() - started
    logger.info(
        "DOCX→PDF conversion finished method=%s prefer_speed=%s elapsed=%.1fs ok=%s path=%s",
        method,
        prefer_speed,
        elapsed,
        bool(converted and Path(converted).is_file()),
        path.name,
    )
    return converted


def convert_docx_to_pdf(path: str | Path, *, prefer_speed: bool = False) -> Path | None:
    """Public wrapper to convert DOCX to a rendered PDF.

    prefer_speed=True uses LibreOffice first (preview). Default prefers Word on Windows
    for export fidelity, then LibreOffice.
    """
    return _convert_docx_to_pdf(Path(path), prefer_speed=prefer_speed)


def pdf_converter_available() -> bool:
    """True when we can render DOCX -> PDF for previews/exports."""
    if _libreoffice_executable() is not None:
        return True
    if sys.platform != "win32":
        return False
    try:
        import win32com.client  # noqa: F401
        return True
    except Exception:
        pass
    try:
        import docx2pdf  # noqa: F401
        return True
    except Exception:
        return False


def _convert_docx_to_pdf_via_libreoffice(path: Path) -> Path | None:
    executable = _libreoffice_executable()
    if not executable:
        return None

    temp_dir = Path(tempfile.mkdtemp(prefix="docx-render-"))
    # LibreOffice often fails on Windows paths with spaces/parentheses; convert a
    # simple ASCII copy under temp_dir instead of the original upload path.
    work_copy = temp_dir / "source.docx"
    try:
        shutil.copy2(path, work_copy)
        result = subprocess.run(
            [
                executable,
                "--headless",
                "--nologo",
                "--nofirststartwizard",
                f"-env:UserInstallation=file:///{temp_dir.as_posix()}/lo-profile",
                "--convert-to",
                "pdf",
                "--outdir",
                str(temp_dir),
                str(work_copy),
            ],
            cwd=str(temp_dir),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=LIBREOFFICE_PDF_TIMEOUT_SEC,
            check=False,
        )
    except Exception:
        shutil.rmtree(temp_dir, ignore_errors=True)
        return None
    if result.returncode != 0:
        shutil.rmtree(temp_dir, ignore_errors=True)
        return None

    pdf_path = temp_dir / "source.pdf"
    if pdf_path.exists():
        return pdf_path
    converted = list(temp_dir.glob("*.pdf"))
    if converted:
        return converted[0]
    shutil.rmtree(temp_dir, ignore_errors=True)
    return None


def _docx_outline_level(paragraph) -> int | None:
    from docx.oxml.ns import qn

    p_pr = paragraph._p.pPr
    if p_pr is None:
        return None
    outline = p_pr.find(qn("w:outlineLvl"))
    if outline is None:
        return None
    value = outline.get(qn("w:val"))
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _read_docx_via_python_docx(path: Path, media_dir: Path | None = None) -> List[TextLocation]:
    from docx import Document

    doc = Document(str(path))
    try:
        from rewrite_engine.docx_numbering import DocxNumberingResolver, iter_paragraphs_with_table_meta

        numbering = DocxNumberingResolver(doc)
    except Exception:
        numbering = None
        iter_paragraphs_with_table_meta = None
    locations: List[TextLocation] = []
    line_number = 0
    page_number = 1
    image_order = 0

    if iter_paragraphs_with_table_meta is not None:
        paragraph_iter = list(iter_paragraphs_with_table_meta(doc))
    else:
        paragraph_iter = [(paragraph, {"in_table": False, "table_index": -1, "row_index": -1, "cell_index": -1}) for paragraph in doc.paragraphs]

    for paragraph_number, (paragraph, table_meta) in enumerate(paragraph_iter, start=1):
        text = paragraph.text.strip()
        has_page_break = bool(paragraph._element.xpath(".//w:br[@w:type='page']"))
        style_name = paragraph.style.name if paragraph.style is not None else ""
        outline_level = _docx_outline_level(paragraph)
        spacing = _docx_paragraph_spacing(paragraph)
        is_heading = style_name.lower().startswith("heading") or (
            outline_level is not None and outline_level <= 5
        )
        style_l = style_name.lower().strip()
        if not is_heading and style_l in {"title", "subtitle", "heading 1", "heading 2", "heading 3"}:
            is_heading = True
        if not is_heading and text:
            bold_chars = 0
            total_chars = 0
            font_sizes: list[float] = []
            for run in paragraph.runs:
                run_text = str(run.text or "")
                if not run_text:
                    continue
                total_chars += len(run_text)
                if run.bold:
                    bold_chars += len(run_text)
                try:
                    if run.font.size is not None:
                        font_sizes.append(float(run.font.size.pt))
                except Exception:
                    pass
            bold_ratio = (bold_chars / total_chars) if total_chars else 0.0
            font_size = max(font_sizes) if font_sizes else 0.0
            if _looks_like_heading(
                text,
                font_size=font_size,
                page_median_font=11.0,
                bold_ratio=bold_ratio,
                gap_before=float(spacing.get("space_before") or 0.0),
            ):
                is_heading = True
                if outline_level is None:
                    outline_level = 0 if font_size >= 13 else 1
        number_label = ""
        if numbering is not None:
            try:
                number_label = str(numbering.label_for_paragraph(paragraph) or "")
            except Exception:
                number_label = ""
        image_blocks = _docx_paragraph_images(paragraph, media_dir, paragraph_number)
        if image_blocks:
            for image_block in image_blocks:
                image_order += 1
                image_block["image_order"] = image_order
        table_kwargs = {
            "in_table": bool(table_meta.get("in_table")),
            "table_index": int(table_meta.get("table_index", -1) if table_meta.get("table_index") is not None else -1),
            "row_index": int(table_meta.get("row_index", -1) if table_meta.get("row_index") is not None else -1),
            "cell_index": int(table_meta.get("cell_index", -1) if table_meta.get("cell_index") is not None else -1),
        }

        if not text and not has_page_break:
            if image_blocks:
                for image_block in image_blocks:
                    locations.append(
                        TextLocation(
                            page_number=page_number,
                            line_number=line_number + 1,
                            paragraph_number=paragraph_number,
                            text=image_block["text"],
                            line_count=1,
                            lines=[image_block["text"]],
                            style_name=style_name,
                            is_heading=False,
                            outline_level=outline_level,
                            number_label="",
                            has_manual_page_break=False,
                            is_blank_paragraph=False,
                            block_type="image",
                            image_path=image_block["image_path"],
                            image_caption=image_block["image_caption"],
                            image_width=image_block["image_width"],
                            image_height=image_block["image_height"],
                            image_order=image_block["image_order"],
                            source_format="docx",
                            **table_kwargs,
                        )
                    )
                    line_number += 1
                continue
            locations.append(
                TextLocation(
                    page_number=page_number,
                    line_number=line_number + 1,
                    paragraph_number=paragraph_number,
                    text="",
                    line_count=1,
                    lines=[],
                    style_name=style_name,
                    is_heading=False,
                    outline_level=outline_level,
                    number_label="",
                    has_manual_page_break=False,
                    is_blank_paragraph=True,
                    source_format="docx",
                    **spacing,
                    **table_kwargs,
                )
            )
            line_number += 1
            continue

        lines = [line.strip() for line in text.splitlines() if line.strip()] or [text]
        start_line_number = line_number + 1
        locations.append(
            TextLocation(
                page_number=page_number,
                line_number=start_line_number,
                paragraph_number=paragraph_number,
                text=text,
                line_count=len(lines),
                lines=lines,
                style_name=style_name,
                is_heading=is_heading,
                outline_level=outline_level,
                number_label=number_label,
                has_manual_page_break=has_page_break,
                is_blank_paragraph=False,
                source_format="docx",
                **spacing,
                **table_kwargs,
            )
        )
        line_number += len(lines)
        if has_page_break:
            page_number += 1

    return locations


def _docx_paragraph_spacing(paragraph) -> dict[str, float | str]:
    paragraph_format = paragraph.paragraph_format
    rule = paragraph_format.line_spacing_rule
    line_spacing = paragraph_format.line_spacing

    line_spacing_multiple = 0.0
    line_spacing_pt = 0.0
    if isinstance(line_spacing, (int, float)):
        line_spacing_multiple = float(line_spacing)
    elif line_spacing is not None:
        line_spacing_pt = _length_points(line_spacing)

    return {
        "line_spacing_rule": getattr(rule, "name", str(rule or "")),
        "line_spacing": line_spacing_multiple,
        "line_spacing_pt": line_spacing_pt,
        "space_before": _length_points(paragraph_format.space_before),
        "space_after": _length_points(paragraph_format.space_after),
    }


def _length_points(value: Any) -> float:
    if value is None:
        return 0.0
    try:
        return float(value.pt)
    except Exception:
        pass
    try:
        return float(value)
    except Exception:
        return 0.0


def _pdf_page_lines(page) -> list[dict]:
    word_lines = _pdf_page_lines_from_words(page)
    if word_lines:
        return word_lines

    extracted_lines = page.extract_text_lines() or []
    page_lines: list[dict] = []
    previous_bottom: float | None = None
    for raw_line in extracted_lines:
        text = _clean_extracted_line(str(raw_line.get("text", "") or ""))
        if text:
            top = float(raw_line.get("top", 0.0) or 0.0)
            bottom = float(raw_line.get("bottom", top) or top)
            x0 = float(raw_line.get("x0", 0.0) or 0.0)
            x1 = float(raw_line.get("x1", x0) or x0)
            gap_before = max(0.0, top - previous_bottom) if previous_bottom is not None else 0.0
            page_lines.append(
                {
                    "line_number": len(page_lines) + 1,
                    "text": text,
                    "top": top,
                    "bottom": bottom,
                    "x0": x0,
                    "x1": x1,
                    "gap_before": gap_before,
                    "line_height": max(0.0, bottom - top),
                    "font_size": max(0.0, bottom - top),
                }
            )
            previous_bottom = bottom
    return page_lines


def _pdf_page_lines_from_words(page) -> list[dict]:
    try:
        words = page.extract_words(extra_attrs=["upright", "fontname", "size"]) or []
    except Exception:
        try:
            words = page.extract_words(extra_attrs=["upright"]) or []
        except Exception:
            return []

    horizontal_words = [
        word
        for word in words
        if word.get("upright", True) is not False
        and str(word.get("direction", "ltr") or "ltr").lower() == "ltr"
        and str(word.get("text", "") or "").strip()
    ]
    if not horizontal_words:
        return []

    lines: list[list[dict]] = []
    for word in sorted(horizontal_words, key=lambda item: (float(item.get("top", 0.0) or 0.0), float(item.get("x0", 0.0) or 0.0))):
        top = float(word.get("top", 0.0) or 0.0)
        height = max(1.0, float(word.get("bottom", top) or top) - top)
        tolerance = max(2.0, height * 0.35)
        if lines:
            line_top = sum(float(item.get("top", 0.0) or 0.0) for item in lines[-1]) / max(1, len(lines[-1]))
            if abs(top - line_top) <= tolerance:
                lines[-1].append(word)
                continue
        lines.append([word])

    page_lines: list[dict] = []
    previous_bottom: float | None = None
    for line_words in lines:
        ordered_words = sorted(line_words, key=lambda item: float(item.get("x0", 0.0) or 0.0))
        text = _clean_extracted_line(" ".join(str(word.get("text", "") or "") for word in ordered_words))
        if not text:
            continue
        top = min(float(word.get("top", 0.0) or 0.0) for word in ordered_words)
        bottom = max(float(word.get("bottom", top) or top) for word in ordered_words)
        x0 = min(float(word.get("x0", 0.0) or 0.0) for word in ordered_words)
        x1 = max(float(word.get("x1", x0) or x0) for word in ordered_words)
        gap_before = max(0.0, top - previous_bottom) if previous_bottom is not None else 0.0
        sizes = [float(word.get("size", 0.0) or 0.0) for word in ordered_words if float(word.get("size", 0.0) or 0.0) > 0]
        font_size = max(sizes) if sizes else max(0.0, bottom - top)
        bold_flags = [_pdf_font_looks_bold(str(word.get("fontname", "") or "")) for word in ordered_words]
        bold_ratio = (sum(1 for flag in bold_flags if flag) / len(bold_flags)) if bold_flags else 0.0
        page_lines.append(
            {
                "line_number": len(page_lines) + 1,
                "text": text,
                "top": top,
                "bottom": bottom,
                "x0": x0,
                "x1": x1,
                "gap_before": gap_before,
                "line_height": max(0.0, bottom - top),
                "font_size": font_size,
                "bold_ratio": bold_ratio,
            }
        )
        previous_bottom = bottom
    return page_lines


def _pdf_font_looks_bold(fontname: str) -> bool:
    low = str(fontname or "").lower()
    return any(token in low for token in ("bold", "black", "heavy", "semibold", "demibold"))


def _pdf_page_blocks(page, page_number: int, media_dir: Path | None = None, pdf_path: Path | None = None) -> list[dict]:
    blocks: list[dict] = []
    page_width = float(getattr(page, "width", 0.0) or 0.0)
    page_height = float(getattr(page, "height", 0.0) or 0.0)
    blocks.extend(
        {
            "kind": "text",
            "line_number": item["line_number"],
            "text": item["text"],
            "top": item["top"],
            "bottom": item["bottom"],
            "x0": item["x0"],
            "x1": item["x1"],
            "gap_before": item["gap_before"],
            "line_height": item["line_height"],
            "font_size": item["font_size"],
            "bold_ratio": float(item.get("bold_ratio", 0.0) or 0.0),
            "page_width": page_width,
            "page_height": page_height,
        }
        for item in _pdf_page_lines(page)
    )
    image_index = 0
    for image in sorted(page.images or [], key=lambda item: float(item.get("top", 0.0) or 0.0)):
        x0 = float(image.get("x0", 0.0) or 0.0)
        x1 = float(image.get("x1", x0) or x0)
        top = float(image.get("top", 0.0) or 0.0)
        bottom = float(image.get("bottom", top) or top)
        width = max(0.0, x1 - x0)
        height = max(0.0, bottom - top)
        # Skip PDF drawing crumbs / zero-height stamps; keep real figures only.
        if width < 40.0 or height < 40.0 or (width * height) < 4000.0:
            continue
        image_index += 1
        image_path = _save_pdf_image_region(
            page, page_number, image_index, (x0, top, x1, bottom), media_dir, pdf_path=pdf_path
        )
        blocks.append(
            {
                "kind": "image",
                "line_number": max(1, len(blocks) + 1),
                "text": f"[Image {image_index}]",
                "top": top,
                "bottom": bottom,
                "x0": x0,
                "x1": x1,
                "gap_before": 0.0,
                "line_height": max(1.0, height),
                "image_path": image_path,
                "image_caption": f"Image {image_index}",
                "image_width": width,
                "image_height": height,
                "image_order": image_index,
                "page_width": page_width,
                "page_height": page_height,
            }
        )
    blocks.sort(key=lambda item: (float(item.get("top", 0.0) or 0.0), item.get("kind") != "image"))
    previous_bottom: float | None = None
    for block in blocks:
        top = float(block.get("top", 0.0) or 0.0)
        block["gap_before"] = max(0.0, top - previous_bottom) if previous_bottom is not None else 0.0
        previous_bottom = float(block.get("bottom", top) or top)
    return blocks


def _spire_page_lines(raw_text: str) -> list[tuple[int, str]]:
    page_lines: list[tuple[int, str]] = []
    for raw_line in raw_text.splitlines():
        text = _clean_extracted_line(raw_line)
        if text:
            page_lines.append((len(page_lines) + 1, text))
    return page_lines


def _clean_extracted_line(raw_line: str) -> str:
    line = raw_line.replace("\r", "").strip()
    if not line:
        return ""
    if line == "Evaluation Warning: The document was created with Spire.Doc for Python.":
        return ""
    return line


def _append_page_blocks(
    locations: List[TextLocation],
    page_number: int,
    paragraph_number: int,
    page_blocks: list[dict],
) -> int:
    current_lines: list[dict] = []
    font_sizes = [
        float(block.get("font_size", 0.0) or 0.0)
        for block in page_blocks
        if str(block.get("kind", "text")) != "image" and float(block.get("font_size", 0.0) or 0.0) > 0
    ]
    median_font = 0.0
    if font_sizes:
        ordered = sorted(font_sizes)
        median_font = ordered[len(ordered) // 2]

    def flush_lines(lines: list[dict]) -> None:
        nonlocal paragraph_number
        if not lines:
            return
        paragraph_number += 1
        locations.append(
            _paragraph_location(
                page_number,
                paragraph_number,
                lines,
                page_median_font=median_font,
            )
        )

    for block in page_blocks:
        if str(block.get("kind", "text")) == "image":
            flush_lines(current_lines)
            current_lines = []
            paragraph_number += 1
            locations.append(
                TextLocation(
                    page_number=page_number,
                    line_number=int(block.get("line_number", 1) or 1),
                    paragraph_number=paragraph_number,
                    text=str(block.get("text", "") or "[Image]"),
                    line_count=1,
                    lines=[str(block.get("text", "") or "[Image]")],
                    is_heading=False,
                    is_blank_paragraph=False,
                    gap_before=float(block.get("gap_before", 0.0) or 0.0),
                    line_height=float(block.get("line_height", 0.0) or 0.0),
                    block_type="image",
                    image_path=str(block.get("image_path", "") or ""),
                    image_caption=str(block.get("image_caption", "") or ""),
                    image_width=float(block.get("image_width", 0.0) or 0.0),
                    image_height=float(block.get("image_height", 0.0) or 0.0),
                    image_order=int(block.get("image_order", 0) or 0),
                    source_format="pdf",
                    x0=float(block.get("x0", 0.0) or 0.0),
                    x1=float(block.get("x1", 0.0) or 0.0),
                    top=float(block.get("top", 0.0) or 0.0),
                    bottom=float(block.get("bottom", 0.0) or 0.0),
                    page_width=float(block.get("page_width", 0.0) or 0.0),
                    page_height=float(block.get("page_height", 0.0) or 0.0),
                )
            )
            continue

        text = str(block.get("text", "") or "")
        font_size = float(block.get("font_size", 0.0) or 0.0)
        bold_ratio = float(block.get("bold_ratio", 0.0) or 0.0)
        run_in = _split_run_in_section_heading(text)
        if run_in:
            heading_text, body_text = run_in
            flush_lines(current_lines)
            current_lines = []
            heading_block = dict(block)
            heading_block["text"] = heading_text
            flush_lines([heading_block])
            if body_text:
                body_block = dict(block)
                body_block["text"] = body_text
                current_lines = [body_block]
                if _looks_like_paragraph_end(body_text):
                    flush_lines(current_lines)
                    current_lines = []
            continue

        if _looks_like_heading(
            text,
            font_size=font_size,
            page_median_font=median_font,
            bold_ratio=bold_ratio,
            gap_before=float(block.get("gap_before", 0.0) or 0.0),
        ):
            flush_lines(current_lines)
            current_lines = []
            flush_lines([block])
            continue

        current_lines.append(block)
        if _looks_like_paragraph_end(text):
            flush_lines(current_lines)
            current_lines = []

    flush_lines(current_lines)
    return paragraph_number


def _normalize_apostrophes(text: str) -> str:
    return (
        str(text or "")
        .replace("\u2018", "'")
        .replace("\u2019", "'")
        .replace("\u02bc", "'")
        .replace("\u0060", "'")
        .replace("\u00b4", "'")
    )


def _split_run_in_section_heading(text: str) -> tuple[str, str] | None:
    """Split numbered SOP/URS run-ins and clear top-level title+body run-ins.

    Manuscript abstract labels like 'Background The NEWS is...' stay as body under
    Summary. Real chapter titles jammed into body ('Author's contributions AK…')
    are split so they become standalone outline sections.
    """
    raw = re.sub(r"\s+", " ", _normalize_apostrophes(text)).strip()
    if not raw:
        return None
    # Numbered SOP/URS run-ins: "1. Purpose This document..."
    numbered = re.match(r"^(\d+(?:\.\d+)*\.?\s+[A-Za-z][A-Za-z0-9 /&\-]{1,60})\s+([A-Z].+)$", raw)
    if numbered:
        heading_part = numbered.group(1).strip()
        body = numbered.group(2).strip()
        if (
            body
            and len(body.split()) >= 4
            and _looks_like_heading(heading_part)
            and not _looks_like_heading(raw)
        ):
            return heading_part, body

    # Canonical chapter titles glued to following body on the same PDF line.
    for heading in sorted(_CANONICAL_TOP_LEVEL_TITLES, key=len, reverse=True):
        match = re.match(rf"^({re.escape(heading)})\b(?:\s*[:\-–—]\s*|\s+)(.+)$", raw, flags=re.I)
        if not match:
            continue
        body = str(match.group(2) or "").strip()
        if not body or not body[0].isupper():
            continue
        if len(body.split()) < 4:
            continue
        return match.group(1), body
    return None


def _docx_paragraph_images(paragraph, media_dir: Path | None, paragraph_number: int) -> list[dict[str, Any]]:
    image_blocks: list[dict[str, Any]] = []
    try:
        blips = paragraph._element.xpath(".//*[local-name()='blip']")
    except Exception:
        blips = []
    for index, blip in enumerate(blips, start=1):
        rel_id = (
            blip.get("{http://schemas.openxmlformats.org/officeDocument/2006/relationships}embed")
            or blip.get("r:embed")
            or ""
        )
        if not rel_id:
            continue
        part = paragraph.part.related_parts.get(rel_id)
        if part is None:
            continue
        extension = _image_extension_from_content_type(getattr(part, "content_type", "image/png"))
        image_path = ""
        if media_dir is not None:
            target = (media_dir / f"docx-p{paragraph_number}-img{index}.{extension}").resolve()
            image_path = str(target)
            if not target.is_file():
                target.write_bytes(part.blob)
        width, height = _docx_image_extent(paragraph, index - 1)
        image_blocks.append(
            {
                "text": f"[Image {index}]",
                "image_path": image_path,
                "image_caption": f"Image {index}",
                "image_width": width,
                "image_height": height,
            }
        )
    return image_blocks


def _docx_image_extent(paragraph, image_index: int) -> tuple[float, float]:
    try:
        extents = paragraph._element.xpath(".//*[local-name()='extent']")
        if image_index < len(extents):
            extent = extents[image_index]
            cx = float(extent.get("cx", 0.0) or 0.0)
            cy = float(extent.get("cy", 0.0) or 0.0)
            return cx / 9525.0, cy / 9525.0
    except Exception:
        pass
    return 0.0, 0.0


def _image_extension_from_content_type(content_type: str) -> str:
    lowered = str(content_type or "").lower()
    if "jpeg" in lowered or "jpg" in lowered:
        return "jpg"
    if "png" in lowered:
        return "png"
    if "gif" in lowered:
        return "gif"
    if "bmp" in lowered:
        return "bmp"
    return "bin"


def _save_pdf_image_region(
    page,
    page_number: int,
    image_index: int,
    bbox: tuple[float, float, float, float],
    media_dir: Path | None,
    pdf_path: Path | None = None,
) -> str:
    if media_dir is None:
        return ""
    image_path = (media_dir / f"pdf-page{page_number}-img{image_index}.png").resolve()
    if image_path.is_file():
        return str(image_path)
    try:
        cropped = page.crop(bbox)
        page_image = cropped.to_image(resolution=120)
        page_image.original.save(image_path)
        return str(image_path)
    except Exception:
        return _save_pdf_image_region_with_pdfium(pdf_path, page_number, bbox, image_path)


def _save_pdf_image_region_with_pdfium(
    pdf_path: Path | None,
    page_number: int,
    bbox: tuple[float, float, float, float],
    image_path: Path,
) -> str:
    if pdf_path is None:
        return ""
    try:
        import pypdfium2 as pdfium

        scale = 2.0
        pdf = pdfium.PdfDocument(str(pdf_path))
        try:
            pdf_page = pdf[page_number - 1]
            try:
                bitmap = pdf_page.render(scale=scale)
                page_image = bitmap.to_pil().convert("RGB")
            finally:
                close = getattr(pdf_page, "close", None)
                if callable(close):
                    close()
        finally:
            close = getattr(pdf, "close", None)
            if callable(close):
                close()

        x0, top, x1, bottom = bbox
        width, height = page_image.size
        crop_box = (
            max(0, min(width - 1, int(round(x0 * scale)))),
            max(0, min(height - 1, int(round(top * scale)))),
            max(1, min(width, int(round(x1 * scale)))),
            max(1, min(height, int(round(bottom * scale)))),
        )
        if crop_box[2] <= crop_box[0] or crop_box[3] <= crop_box[1]:
            return ""
        page_image.crop(crop_box).save(image_path)
        return str(image_path)
    except Exception:
        return ""


def _align_docx_locations(
    logical_locations: List[TextLocation],
    rendered_pages: list[list[tuple[int, str]]],
) -> List[TextLocation]:
    aligned: List[TextLocation] = []
    cursor_page = 0
    cursor_line = 0

    for entry in logical_locations:
        text = entry.text.strip()
        if not text:
            aligned.append(_docx_location_with_rendered_position(entry, cursor_page, cursor_line))
            cursor_line += max(1, entry.line_count)
            while cursor_page < len(rendered_pages) and cursor_line >= len(rendered_pages[cursor_page]):
                cursor_page += 1
                cursor_line = 0
            continue

        page_index, line_index, matched_lines = _locate_docx_paragraph_lines(
            entry,
            rendered_pages,
            cursor_page,
            cursor_line,
        )

        updated = TextLocation(
            page_number=page_index + 1,
            line_number=line_index + 1,
            paragraph_number=entry.paragraph_number,
            text=entry.text,
            line_count=max(1, len(matched_lines)),
            lines=matched_lines or entry.lines,
            style_name=entry.style_name,
            is_heading=entry.is_heading,
            has_manual_page_break=entry.has_manual_page_break,
            is_blank_paragraph=entry.is_blank_paragraph,
            block_type=entry.block_type,
            image_path=entry.image_path,
            image_caption=entry.image_caption,
            image_width=entry.image_width,
            image_height=entry.image_height,
            image_order=entry.image_order,
            source_format=entry.source_format,
            line_spacing_rule=entry.line_spacing_rule,
            line_spacing=entry.line_spacing,
            line_spacing_pt=entry.line_spacing_pt,
            space_before=entry.space_before,
            space_after=entry.space_after,
            in_table=entry.in_table,
            table_index=entry.table_index,
            row_index=entry.row_index,
            cell_index=entry.cell_index,
        )
        aligned.append(updated)

        cursor_page = page_index
        cursor_line = line_index + max(1, len(matched_lines))
        while cursor_page < len(rendered_pages) and cursor_line >= len(rendered_pages[cursor_page]):
            cursor_page += 1
            cursor_line = 0

    return aligned


def _docx_location_with_rendered_position(entry: TextLocation, page_index: int, line_index: int) -> TextLocation:
    safe_page_index = max(0, page_index)
    return TextLocation(
        page_number=safe_page_index + 1,
        line_number=max(1, line_index + 1),
        paragraph_number=entry.paragraph_number,
        text=entry.text,
        line_count=max(1, entry.line_count),
        lines=entry.lines,
        style_name=entry.style_name,
        is_heading=entry.is_heading,
        has_manual_page_break=entry.has_manual_page_break,
        is_blank_paragraph=entry.is_blank_paragraph,
        gap_before=entry.gap_before,
        line_height=entry.line_height,
        block_type=entry.block_type,
        image_path=entry.image_path,
        image_caption=entry.image_caption,
        image_width=entry.image_width,
        image_height=entry.image_height,
        image_order=entry.image_order,
        source_format=entry.source_format,
        line_spacing_rule=entry.line_spacing_rule,
        line_spacing=entry.line_spacing,
        line_spacing_pt=entry.line_spacing_pt,
        space_before=entry.space_before,
        space_after=entry.space_after,
        x0=entry.x0,
        x1=entry.x1,
        top=entry.top,
        bottom=entry.bottom,
        font_size=entry.font_size,
        pdf_lines=entry.pdf_lines,
        in_table=entry.in_table,
        table_index=entry.table_index,
        row_index=entry.row_index,
        cell_index=entry.cell_index,
    )


def _locate_docx_paragraph_lines(
    entry: TextLocation,
    rendered_pages: list[list[tuple[int, str]]],
    start_page: int,
    start_line: int,
) -> tuple[int, int, list[str]]:
    target = _compact_text(entry.text)
    if not target:
        return max(0, start_page), max(0, start_line), entry.lines or [entry.text]

    for page_index in range(max(0, start_page), len(rendered_pages)):
        page_lines = rendered_pages[page_index]
        line_start = start_line if page_index == start_page else 0
        for line_index in range(line_start, len(page_lines)):
            combined = ""
            matched_lines: list[str] = []
            for candidate_page in range(page_index, len(rendered_pages)):
                candidate_lines = rendered_pages[candidate_page]
                candidate_start = line_index if candidate_page == page_index else 0
                for candidate_line_index in range(candidate_start, len(candidate_lines)):
                    line_text = candidate_lines[candidate_line_index][1]
                    matched_lines.append(line_text)
                    combined += _compact_text(line_text)
                    if combined == target:
                        return page_index, line_index, matched_lines
                    if not target.startswith(combined):
                        matched_lines.pop()
                        break
                else:
                    continue
                break

    fallback_lines = entry.lines or [entry.text]
    return max(0, start_page), max(0, start_line), fallback_lines


def _compact_text(text: str) -> str:
    return re.sub(r"[\W_]+", "", text or "").lower()


def _rendered_docx_line_count_via_aspose(path: Path) -> int:
    try:
        import aspose.words as aw
    except Exception:
        return 0

    doc = aw.Document(str(path))
    doc.update_page_layout()
    enum = aw.layout.LayoutEnumerator(doc)
    total_lines = 0

    while True:
        if enum.type == aw.layout.LayoutEntityType.LINE:
            line_text = _aspose_line_text(enum)
            if line_text and not _is_aspose_evaluation_line(line_text):
                total_lines += 1

        if enum.move_first_child():
            continue

        while not enum.move_next():
            if not enum.move_parent():
                return total_lines


def _aspose_line_text(enum) -> str:
    spans: list[str] = []
    if enum.move_first_child():
        try:
            while True:
                if enum.type.name == "SPAN" and enum.kind in {"TEXT", "SPACES"}:
                    spans.append(enum.text)
                if not enum.move_next():
                    break
        finally:
            enum.move_parent()
    return "".join(spans).strip()


def _is_aspose_evaluation_line(text: str) -> bool:
    if not text:
        return True
    if text == "ś":
        return True
    lower = text.lower()
    return (
        lower.startswith("created with an evaluation copy of aspose.words")
        or "temporary-license" in lower
    )


def _paragraph_location(
    page_number: int,
    paragraph_number: int,
    lines: Iterable[dict],
    *,
    page_median_font: float = 0.0,
) -> TextLocation:
    collected = list(lines)
    first_line = int(collected[0].get("line_number", 1) or 1) if collected else 1
    raw_lines = [str(line.get("text", "") or "") for line in collected]
    text = _repair_wrapped_pdf_table_definition_text(raw_lines) or " ".join(raw_lines)
    first_gap_before = float(collected[0].get("gap_before", 0.0) or 0.0) if collected else 0.0
    first_line_height = float(collected[0].get("line_height", 0.0) or 0.0) if collected else 0.0
    top = min(float(line.get("top", 0.0) or 0.0) for line in collected) if collected else 0.0
    bottom = max(float(line.get("bottom", 0.0) or 0.0) for line in collected) if collected else 0.0
    x0 = min(float(line.get("x0", 0.0) or 0.0) for line in collected) if collected else 0.0
    x1 = max(float(line.get("x1", 0.0) or 0.0) for line in collected) if collected else 0.0
    font_size = max(float(line.get("font_size", 0.0) or 0.0) for line in collected) if collected else 0.0
    bold_ratio = max(float(line.get("bold_ratio", 0.0) or 0.0) for line in collected) if collected else 0.0
    page_width = max(float(line.get("page_width", 0.0) or 0.0) for line in collected) if collected else 0.0
    page_height = max(float(line.get("page_height", 0.0) or 0.0) for line in collected) if collected else 0.0
    is_heading = _looks_like_heading(
        text,
        font_size=font_size,
        page_median_font=page_median_font,
        bold_ratio=bold_ratio,
        gap_before=first_gap_before,
    )
    return TextLocation(
        page_number=page_number,
        line_number=first_line,
        paragraph_number=paragraph_number,
        text=text,
        line_count=len(raw_lines),
        lines=raw_lines,
        is_heading=is_heading,
        outline_level=_pdf_heading_outline_level(
            text,
            is_heading=is_heading,
            font_size=font_size,
            page_median_font=page_median_font,
        ),
        is_blank_paragraph=False,
        gap_before=first_gap_before,
        line_height=first_line_height,
        source_format="pdf",
        x0=x0,
        x1=x1,
        top=top,
        bottom=bottom,
        page_width=page_width,
        page_height=page_height,
        font_size=font_size,
        pdf_lines=[
            {
                "text": str(line.get("text", "") or ""),
                "top": float(line.get("top", 0.0) or 0.0),
                "bottom": float(line.get("bottom", 0.0) or 0.0),
                "x0": float(line.get("x0", 0.0) or 0.0),
                "x1": float(line.get("x1", 0.0) or 0.0),
                "font_size": float(line.get("font_size", 0.0) or 0.0),
                "page_width": float(line.get("page_width", 0.0) or 0.0),
                "page_height": float(line.get("page_height", 0.0) or 0.0),
            }
            for line in collected
        ],
    )


def _repair_wrapped_pdf_table_definition_text(raw_lines: list[str]) -> str:
    if len(raw_lines) < 2:
        return ""
    first = str(raw_lines[0] or "").strip()
    second = str(raw_lines[1] or "").strip()
    match = re.match(
        r"^([a-z]\.)\s+([A-Z][A-Za-z-]{2,30})\s+((?:An?|The)\s+[a-z]\w+\b.*)$",
        first,
    )
    if not match:
        return ""
    second_match = re.match(r"^([A-Z][A-Za-z-]{2,30})\s+([a-z]\w+\b.*)$", second)
    if not second_match:
        return ""
    marker, first_label, first_definition = match.groups()
    second_label, second_definition = second_match.groups()
    repaired_lines = [
        f"{marker} {first_label} {second_label} {first_definition} {second_definition}",
        *raw_lines[2:],
    ]
    return " ".join(line for line in repaired_lines if str(line or "").strip())


def _looks_like_paragraph_end(line: str) -> bool:
    return line.endswith((".", "?", "!", ":")) or len(line.split()) >= 28


_COMMON_SECTION_HEADINGS = {
    # Scientific / manuscript
    "abstract",
    "summary",
    "background",
    "methods",
    "method",
    "materials and methods",
    "results",
    "findings",
    "discussion",
    "conclusion",
    "conclusions",
    "interpretation",
    "funding",
    "introduction",
    "references",
    "bibliography",
    "acknowledgements",
    "acknowledgments",
    "appendix",
    "appendices",
    "supplementary material",
    "supplementary materials",
    "author contributions",
    "author's contributions",
    "authors contributions",
    "declaration of interests",
    "conflicts of interest",
    "conflict of interest",
    "data sharing",
    "data availability",
    "ethics",
    "ethics approval",
    "research in context",
    "evidence before this study",
    "added value of this study",
    "implications of all the available evidence",
    "limitations",
    "strengths and limitations",
    # Common manuscript subsections
    "study design",
    "study design & data",
    "study design and data",
    "study population",
    "study cohort",
    "patient population",
    "data sources",
    "data source",
    "data collection",
    "outcome measures",
    "primary outcome",
    "secondary outcomes",
    "outcomes",
    "statistical analysis",
    "statistical methods",
    "model development",
    "model validation",
    "external validation",
    "internal validation",
    "feature selection",
    "sensitivity analysis",
    "subgroup analysis",
    "missing data",
    "sample size",
    "inclusion criteria",
    "exclusion criteria",
    "participants",
    "procedures",
    "interventions",
    "measures",
    "analysis",
    "main findings",
    "comparison with previous studies",
    "clinical implications",
    "future research",
    "role of the funding source",
    "panel",
    "research in context panel",
    # SOP / URS / controlled docs
    "purpose",
    "objective",
    "objectives",
    "scope",
    "responsibility",
    "responsibilities",
    "definitions",
    "abbreviations",
    "references and applicable documents",
    "procedure",
    "procedures",
    "process",
    "requirements",
    "functional requirements",
    "user requirements",
    "system requirements",
    "acceptance criteria",
    "revision history",
    "document history",
    "annexure",
    "annexures",
    "attachments",
    "safety",
    "precautions",
    "overview",
    "executive summary",
}


_CANONICAL_TOP_LEVEL_TITLES = {
    "abstract",
    "summary",
    "executive summary",
    "introduction",
    "methods",
    "method",
    "materials and methods",
    "results",
    "discussion",
    "conclusion",
    "conclusions",
    "references",
    "bibliography",
    "acknowledgements",
    "acknowledgments",
    "appendix",
    "appendices",
    "supplementary material",
    "supplementary materials",
    "author contributions",
    "author's contributions",
    "authors contributions",
    "declaration of interests",
    "conflicts of interest",
    "conflict of interest",
    "data sharing",
    "data availability",
    "ethics",
    "ethics approval",
    "research in context",
    "limitations",
    "strengths and limitations",
    "purpose",
    "objective",
    "objectives",
    "scope",
    "responsibility",
    "responsibilities",
    "definitions",
    "abbreviations",
    "procedure",
    "procedures",
    "requirements",
    "revision history",
    "document history",
}


_ABSTRACT_NESTED_LABELS = {
    "background",
    "methods",
    "method",
    "findings",
    "results",
    "interpretation",
    "funding",
    "conclusions",
    "conclusion",
    "objectives",
    "objective",
}


def _pdf_heading_outline_level(
    text: str,
    *,
    is_heading: bool,
    font_size: float = 0.0,
    page_median_font: float = 0.0,
) -> int | None:
    """Map PDF headings to Word-like outline levels (0=H1, 1=H2, …).

    Uses typography first: larger-than-body titles are top-level. Body-sized labels
    nest under the previous larger title unless they are canonical chapter titles
    (Introduction, References, Declaration of interests, …).
    """
    if not is_heading:
        return None
    core = re.sub(r"\s+", " ", _normalize_apostrophes(text)).strip()
    if not core:
        return None
    normalized = core.lower().rstrip(":")

    numbered = re.match(r"^(\d+(?:\.\d+)*)(?:[\.\)])?\s+\S", core)
    if numbered:
        raw = numbered.group(1)
        parts = [part for part in raw.split(".") if part != ""]
        # SOP-style "1.0" / "10.0" stay top-level.
        if len(parts) == 2 and parts[1] == "0":
            return 0
        return max(0, len(parts) - 1)

    if font_size > 0 and page_median_font > 0 and font_size >= page_median_font * 1.12:
        return 0
    if normalized in _CANONICAL_TOP_LEVEL_TITLES:
        # Body-font abstract labels (Methods/Findings under Summary) nest as H2.
        if (
            normalized in _ABSTRACT_NESTED_LABELS
            and font_size > 0
            and page_median_font > 0
            and font_size < page_median_font * 1.08
        ):
            return 1
        return 0
    # Body-sized nested labels (Evidence before this study, Study Design, …).
    return 1


def _demote_in_summary_abstract_labels(locations: list[TextLocation]) -> list[TextLocation]:
    """Force abstract Methods/Findings/… under Summary to nest until next chapter title."""
    in_summary = False
    updated: list[TextLocation] = []
    for location in locations:
        text = re.sub(r"\s+", " ", _normalize_apostrophes(location.text)).strip().lower().rstrip(":")
        if location.is_heading and text in {"summary", "abstract", "executive summary"}:
            in_summary = True
            updated.append(location)
            continue
        if location.is_heading and text in _CANONICAL_TOP_LEVEL_TITLES and text not in _ABSTRACT_NESTED_LABELS:
            in_summary = False
        if in_summary and location.is_heading and text in _ABSTRACT_NESTED_LABELS:
            updated.append(replace(location, outline_level=1))
            continue
        updated.append(location)
    return updated


def _strip_noisy_appendix_figure_headings(locations: list[TextLocation]) -> list[TextLocation]:
    """After References, keep only clear Figures/Tables titles — drop panel/table-cell crumbs."""
    past_references = False
    reached_body = False
    title_meta = {
        "affiliations",
        "affiliation",
        "corresponding author",
        "corresponding author details",
        "corresponding author details *",
        "authors",
        "author list",
    }
    keep_titles = {
        "figures",
        "figure",
        "tables",
        "table",
        "appendix",
        "appendices",
        "supplementary material",
        "supplementary materials",
        "supplement",
        "supplements",
    }
    updated: list[TextLocation] = []
    for location in locations:
        text = re.sub(r"\s+", " ", _normalize_apostrophes(location.text)).strip()
        normalized = text.lower().rstrip(":*").strip()
        if location.is_heading and normalized in {"summary", "abstract", "executive summary", "introduction", "research in context"}:
            reached_body = True
        if location.is_heading and normalized in {"references", "bibliography"}:
            past_references = True
            updated.append(location)
            continue
        if (not reached_body) and location.is_heading:
            if normalized in title_meta or normalized.startswith("corresponding author"):
                updated.append(replace(location, is_heading=False, outline_level=None))
                continue
            # Drop long title-page blurb fragments caught as headings.
            if len(text.split()) > 8 and normalized not in _CANONICAL_TOP_LEVEL_TITLES:
                updated.append(replace(location, is_heading=False, outline_level=None))
                continue
        if past_references and location.is_heading:
            words = text.split()
            is_keep = (
                normalized in keep_titles
                or normalized.startswith("figure ")
                or normalized.startswith("fig.")
                or normalized.startswith("table ")
                or normalized in _COMMON_SECTION_HEADINGS
            )
            # Allow short title-case captions like "Table 1: Baseline characteristics..."
            if not is_keep and len(words) <= 14 and re.match(r"^(Figure|Fig\.?|Table)\b", text, re.I):
                is_keep = True
            if not is_keep:
                updated.append(replace(location, is_heading=False, outline_level=None))
                continue
            updated.append(replace(location, outline_level=0 if normalized in keep_titles else 1))
            continue
        updated.append(location)
    return updated


def _looks_like_heading(
    text: str,
    *,
    font_size: float = 0.0,
    page_median_font: float = 0.0,
    bold_ratio: float = 0.0,
    gap_before: float = 0.0,
) -> bool:
    """Auto-detect section headings for arbitrary PDFs (manuscripts, SOP/URS, reports)."""
    stripped = text.strip()
    if not stripped:
        return False
    core = re.sub(r"[\d\*†‡§¶#]+$", "", stripped).strip()
    core = re.sub(r"\s+", " ", _normalize_apostrophes(core))
    if not core:
        return False

    low = core.lower()
    if re.match(r"^[●•▪◦▶►]\s*", core):
        return False
    if re.search(r"\b(doi:|medrxiv|biorxiv|preprint|copyright holder|international license)\b", low):
        return False
    if re.search(r"\bpage\s+\d+\s+of\s+\d+\b", low):
        return False
    if re.search(r"\b\d{1,2}:\d{2}(?::\d{2})?\s*(utc|gmt|ist)?\b", low):
        return False
    if re.search(r"\bn\s*=\s*\d", low):
        return False
    # Table / stats crumbs that look like headings: "COPD, %", "95% CI", "Mean BMI"
    if re.search(r"[%]|\b(ci|sd|iqr|n/?a|p[\s\-]?value)\b", low) and len(core.split()) <= 5:
        return False
    if re.fullmatch(r"[A-Za-z][A-Za-z0-9\-/ ]{0,24},\s*%", core):
        return False
    # Single-letter / acronym panel rows from figures/tables: "A B C", "D E F"
    if 1 <= len(core.split()) <= 6 and all(re.fullmatch(r"[A-Z0-9]{1,4}", w) for w in core.split()):
        return False
    # Affiliation / author dumps: multiple commas or role markers.
    if core.count(",") >= 2 and not re.match(r"^\d+(?:\.\d+)*", core):
        return False
    if core.count(",") == 1 and not re.match(r"^\d+(?:\.\d+)*", core):
        if re.search(r"\b(university|hospital|department|phd|md|affiliate|denmark|sweden|norway)\b", low):
            return False
        if len(core.split()) > 8:
            return False

    # Bibliography / citation lines
    if re.match(r"^\d{1,3}[\.\)]?\s+[A-Z][A-Za-z'\-]+(?:\s+[A-Z]\.?){0,4}[,]", core):
        return False
    if re.match(r"^\d{1,3}[\.\)]?\s+[A-Z][A-Za-z'\-]+(?:\s+[A-Z][A-Za-z'\-]+)?\s+et\s+al\b", core, re.I):
        return False
    if re.match(r"^\d{1,3}[\.\)]?\s+[A-Z][A-Za-z'\-]+\s+[A-Z]\.\s+[A-Z]", core):
        return False
    if re.match(r"^\d{1,3}[\.\)]?\s+[A-Za-z0-9._-]+/[A-Za-z0-9._-]+", core):
        return False
    # Numbered surname fragments from references: "1 Gerry", "12 Smith"
    if re.match(r"^\d{1,3}[\.\)]?\s+[A-Z][a-z]+$", core):
        leftover = re.sub(r"^\d{1,3}[\.\)]?\s+", "", core).strip().lower()
        if leftover not in _COMMON_SECTION_HEADINGS | _CANONICAL_TOP_LEVEL_TITLES:
            return False

    words = core.split()
    ends_with_colon = core.endswith(":")
    normalized = core.lower().rstrip(":")
    # Abstract-style lead-in on same line as body ("Background The NEWS is...") is not a heading.
    # Keep abstract labels as body; genuine chapter titles are handled by run-in split.
    if len(words) >= 4 and not ends_with_colon:
        first = words[0].lower().rstrip(":")
        inline_lead_ins = {
            "background",
            "methods",
            "method",
            "findings",
            "results",
            "interpretation",
            "funding",
            "conclusions",
            "conclusion",
            "objectives",
            "objective",
            "aim",
            "aims",
            "purpose",
            "design",
            "setting",
            "participants",
            "interventions",
            "outcomes",
        }
        if first in inline_lead_ins and words[1][:1].isupper():
            if not re.match(r"^\d+(?:\.\d+)*", core):
                return False
    # Exact known heading (optionally trailing colon).
    if normalized in _COMMON_SECTION_HEADINGS:
        return True
    for heading in _CANONICAL_TOP_LEVEL_TITLES:
        if normalized == heading:
            return True

    # Numbered section titles: "1. Purpose", "3.1 Scope", "2 Definitions"
    numbered = re.match(r"^(\d+(?:\.\d+)*)(?:[\.\)])?\s+(.+)$", core)
    if numbered:
        rest = str(numbered.group(2) or "").strip()
        rest_words = rest.split()
        if not rest or not rest[0].isupper():
            return False
        if len(rest_words) > 12 or rest.endswith((".", "?", "!")):
            return False
        # Requirement sentences: "1. The High Pressure Homogenizer..."
        if re.match(r"^(The|A|An|This|These|Those|Each|All|Any|Users?|System)\b", rest):
            return False
        if re.match(r"^[A-Z][A-Za-z'\-]+(?:\s+[A-Z]{1,3}\.?){0,4},", rest):
            return False
        if re.fullmatch(r"[A-Z][a-z]+(?:\s+[A-Z]\.?)?(?:\s+[A-Z][a-z]+){0,2}", rest):
            # "1 Gerry" / "1 John Smith" — keep known headings like "1. Purpose"
            if rest.lower().rstrip(":") not in _COMMON_SECTION_HEADINGS | _CANONICAL_TOP_LEVEL_TITLES:
                return False
        if _looks_like_person_name_line(rest):
            return False
        if re.search(r"\b(university|hospital|department|phd|affiliate)\b", rest, re.I):
            return False
        # Prefer concise heading-like remainder (colon OK for "1. Scope:").
        if len(rest_words) <= 10:
            return True
        return False

    # Larger-than-body font + short title-case line (generic visual heading cue)
    if font_size > 0 and page_median_font > 0 and font_size >= page_median_font * 1.12:
        if _looks_like_generic_title_case_heading(core.rstrip(":")):
            return True
        if normalized in _COMMON_SECTION_HEADINGS | _CANONICAL_TOP_LEVEL_TITLES:
            return True

    # Body-sized bold/semi-bold short titles (nested under a larger parent title).
    if (
        bold_ratio >= 0.55
        and 1 <= len(words) <= 12
        and len(core) <= 100
        and not core.endswith((".", "?", "!"))
        and "|" not in core
        and _looks_like_nested_bold_title(core.rstrip(":"))
    ):
        return True

    # Spaced short title after a larger vertical gap (common PDF subsection cue).
    if (
        gap_before >= 10.0
        and 1 <= len(words) <= 10
        and len(core) <= 90
        and not core.endswith((".", "?", "!"))
        and "|" not in core
        and _looks_like_generic_title_case_heading(core.rstrip(":"))
    ):
        return True

    # Short colon labels: "Statistical analysis:", "Outcome measures:"
    if ends_with_colon and 1 <= len(words) <= 8 and len(core) <= 80:
        label = core.rstrip(":").strip()
        if label and _looks_like_generic_title_case_heading(label):
            return True

    # ALL CAPS short titles (common in SOP PDFs)
    if core.isupper() and len(words) <= 10 and not core.endswith((".", "?", "!")):
        if all(re.fullmatch(r"[A-Z]", word) for word in words):
            return False
        if all(re.fullmatch(r"[A-Z0-9][A-Z0-9\-]{0,12}", word) for word in words):
            if normalized not in _COMMON_SECTION_HEADINGS and len(words) <= 4:
                return False
        return True

    return False


def _looks_like_person_name_line(core: str) -> bool:
    text = re.sub(r"\s+", " ", str(core or "")).strip()
    if not text or len(text.split()) > 5:
        return False
    # Hyphenated / accented given+family names without section vocabulary.
    if re.fullmatch(
        r"[A-ZÀ-ÖØ-Þ][A-Za-zÀ-ÖØ-öø-ÿ'\-]+(?:\s+[A-ZÀ-ÖØ-Þ]\.?)?(?:\s+[A-ZÀ-ÖØ-Þ][A-Za-zÀ-ÖØ-öø-ÿ'\-]+){1,3}",
        text,
        flags=re.UNICODE,
    ):
        low = text.lower()
        if any(
            token in low
            for token in (
                " and ",
                " of ",
                " for ",
                " data",
                " study",
                " analysis",
                " methods",
                " results",
                " missing",
                " role ",
            )
        ):
            return False
        return True
    return False


def _looks_like_nested_bold_title(core: str) -> bool:
    words = core.split()
    if not words:
        return False
    if _looks_like_person_name_line(core):
        return False
    # Allow short known phrases; require 2+ tokens for generic bold titles.
    if len(words) == 1:
        return words[0].lower().rstrip(":") in _COMMON_SECTION_HEADINGS | _CANONICAL_TOP_LEVEL_TITLES
    # Figure/table panel crumbs: "NEWS NEWS-Light", "DEWS XGB-EWS"
    if all(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9\-]{0,20}", w) for w in words) and all(
        sum(ch.islower() for ch in w) <= 2 for w in words
    ):
        # Acronym-heavy labels (mostly uppercase / short stubs)
        upperish = sum(1 for w in words if w[:1].isupper() and sum(ch.islower() for ch in w) <= 2)
        if upperish == len(words):
            return False
    if re.search(
        r"\b(author details|corresponding author|overall|deceased|alive|observed|"
        r"counterfactual|propensity|characteristic|supplemental|previous icu|"
        r"embeddings|fte|cross validation)\b",
        core,
        re.I,
    ):
        return False
    stop = {"and", "or", "of", "the", "in", "for", "to", "a", "an", "on", "at", "with", "by", "all", "this", "before", "&"}
    content = [w for w in words if w.lower().strip(",:;&") not in stop]
    if not content:
        return False
    capped = sum(1 for w in content if w[:1].isupper())
    return capped / max(1, len(content)) >= 0.55


def _looks_like_generic_title_case_heading(core: str) -> bool:
    words = core.split()
    if not words or len(words) > 10 or len(core) > 90:
        return False
    if core.endswith((".", "?", "!")) or core[0].islower():
        return False
    if _looks_like_person_name_line(core):
        return False
    if len(words) == 1:
        return words[0].lower().rstrip(":") in _COMMON_SECTION_HEADINGS | _CANONICAL_TOP_LEVEL_TITLES
    if re.search(
        r"\b(university|hospital|department|phd|md|affiliate|doi|preprint|license|population|curve|risk|embeddings)\b",
        core,
        re.I,
    ):
        return False
    stop = {"and", "or", "of", "the", "in", "for", "to", "a", "an", "on", "at", "with", "by", "&"}
    content = [w for w in words if w.lower().strip(",:;&") not in stop]
    if not content:
        return False
    capped = sum(1 for w in content if w[:1].isupper() or w in {"&", "/"})
    if capped / max(1, len(content)) < 0.7:
        return False
    if core.count(",") >= 2:
        return False
    if sum(ch.isdigit() for ch in core) > 2:
        return False
    return True
