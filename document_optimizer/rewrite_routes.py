from __future__ import annotations

import asyncio
import base64
import contextlib
import copy
import hashlib
import json
import logging
import re
import shutil
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, BackgroundTasks, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

from document_reader import read_document
from llm_integration import LLMReviewError, generate_text_response
from rewrite_engine.audit_logger import log_decision
from rewrite_engine.change_applier import apply_suggestion
from rewrite_engine.docx_html_preview import (
    render_docx_editor_document_html,
    render_docx_preview_fragments,
    render_docx_preview_html,
    render_docx_section_range_html,
)
from rewrite_engine.docx_exporter import export_preview_to_docx
from rewrite_engine.docx_mutator import apply_suggestion_to_docx, ensure_preview_docx_copy
from rewrite_engine.docx_numbering import preview_numbering_is_corrupt, validate_numbering_against_source
from rewrite_engine.preview_renderer import build_original_blocks, build_preview_blocks
from rewrite_engine.rewrite_session import RewriteSession
from rewrite_engine.section_mapper import (
    build_section_map,
    build_navigation_groups,
    map_issues_to_sections,
    _CANONICAL_CHAPTER_TITLES,
)
from rewrite_engine.suggestion_generator import generate_rewrite_suggestions
from rewrite_engine.suggestion_store import SuggestionStore

logger = logging.getLogger(__name__)

_STALE_SUGGESTION_GENERATING_SECONDS = 90
_session_generation_locks: dict[str, asyncio.Lock] = {}


def _ensure_suggestion_partition(session: RewriteSession, store: SuggestionStore | None = None) -> RewriteSession:
    """Move non-actionable suggestions out of llm_suggestions into failed_suggestions."""
    from rewrite_pipeline.diagnostics import summarize_session_diagnostics
    from rewrite_pipeline.suggestion_filter import partition_suggestions, summarize_rewrite_filter

    if not isinstance(session.failed_suggestions, list):
        session.failed_suggestions = []
    if not isinstance(session.llm_suggestions, list):
        session.llm_suggestions = []

    validated, newly_failed = partition_suggestions(session.llm_suggestions)
    changed = len(validated) != len(session.llm_suggestions) or bool(newly_failed)
    if newly_failed:
        failed_by_id: dict[str, dict[str, Any]] = {
            str(item.get("suggestion_id") or f"failed-{idx}"): item
            for idx, item in enumerate(session.failed_suggestions or [])
        }
        for item in newly_failed:
            key = str(item.get("suggestion_id") or "").strip() or f"failed-{len(failed_by_id)}"
            failed_by_id[key] = item
        session.failed_suggestions = list(failed_by_id.values())
        session.llm_suggestions = validated
    elif changed:
        session.llm_suggestions = validated

    if changed or "rewrite_filter_summary" not in (session.meta or {}):
        filter_summary = summarize_rewrite_filter(
            validated=list(session.llm_suggestions or []),
            failed=list(session.failed_suggestions or []),
        )
        session.meta = dict(session.meta or {})
        session.meta["rewrite_filter_summary"] = {
            key: value for key, value in filter_summary.items() if key != "failed_suggestions"
        }
        session.meta["diagnostics_summary"] = summarize_session_diagnostics(
            list(session.llm_suggestions or []),
            failed_suggestions=list(session.failed_suggestions or []),
        )
        if store is not None and changed:
            session.touch()
            store.save(session)
    return session


def _session_generation_lock(session_id: str) -> asyncio.Lock:
    """Serialize suggestion generation per session (HTTP + background)."""
    lock = _session_generation_locks.get(session_id)
    if lock is None:
        lock = asyncio.Lock()
        _session_generation_locks[session_id] = lock
    return lock


def _recover_stale_suggestion_generation(session: RewriteSession, store: SuggestionStore) -> RewriteSession:
    """Unstick sessions left with suggestions_generating=True after a crash/timeout."""
    meta = dict(session.meta or {})
    if session.suggestions_generated or not meta.get("suggestions_generating"):
        return session
    try:
        updated = datetime.fromisoformat(str(session.updated_at or session.created_at))
        if updated.tzinfo is None:
            updated = updated.replace(tzinfo=timezone.utc)
        age = (datetime.now(timezone.utc) - updated).total_seconds()
    except Exception:
        age = _STALE_SUGGESTION_GENERATING_SECONDS + 1
    if age < _STALE_SUGGESTION_GENERATING_SECONDS:
        return session
    logger.warning(
        "Recovering stale suggestion generation for session %s (age=%.0fs)",
        session.session_id,
        age,
    )
    session.meta = meta
    session.meta["suggestions_generating"] = False
    if not isinstance(session.llm_suggestions, list):
        session.llm_suggestions = []
    # Empty interrupted runs must be regenerable — do not lock as "complete".
    if not session.llm_suggestions:
        session.suggestions_generated = False
        session.meta["suggestions_error"] = (
            "Suggestion generation was interrupted. Regenerating edit options…"
        )
        session.meta["needs_regeneration"] = True
    else:
        session.suggestions_generated = True
        session.meta["suggestions_error"] = (
            session.meta.get("suggestions_error")
            or "Suggestion generation timed out or was interrupted. Refresh or regenerate edit options."
        )
        session.meta.pop("needs_regeneration", None)
    session.touch()
    store.save(session)
    return session


def _dedupe_change_list(items: list[dict[str, Any]] | None, suggestion_id: str) -> list[dict[str, Any]]:
    sid = str(suggestion_id or "").strip()
    return [item for item in (items or []) if str(item.get("suggestion_id") or "").strip() != sid]


def _looks_like_interrupted_generation(error: str | None) -> bool:
    text = str(error or "").lower()
    return any(token in text for token in ("interrupted", "timed out", "regenerat", "timeout"))


def _normalize_match_text(value: str) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip().lower()
    return re.sub(r"^(?:[a-z]\.|[0-9]+(?:\.[0-9]+)*\.|[ivxlcdm]+\.)\s+", "", text, flags=re.IGNORECASE)


def _remap_checklist_issues_to_docx_entries(
    issues: list[dict[str, Any]],
    entries: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Align checklist evidence (often from PDF analysis) to converted-DOCX paragraph numbers."""
    remapped: list[dict[str, Any]] = []
    for issue in issues:
        row = dict(issue)
        issue_text = str(issue.get("original_text") or "").strip()
        lines = [line.strip() for line in issue_text.splitlines() if line.strip()]
        if len(lines) < 2:
            lines = [
                part.strip()
                for part in re.split(r"(?<=[.:;])\s+", issue_text)
                if part.strip()
            ] or ([issue_text] if issue_text else [])
        needles = [_normalize_match_text(line) for line in lines if _normalize_match_text(line)]
        matched_numbers: list[int] = []
        for entry in entries:
            paragraph_number = int(entry.get("paragraph_number", 0) or 0)
            if not paragraph_number:
                continue
            entry_key = _normalize_match_text(str(entry.get("text") or ""))
            if not entry_key:
                continue
            for needle in needles:
                if entry_key == needle or (
                    len(needle) > 12 and (needle[:80] in entry_key or entry_key[:80] in needle)
                ):
                    matched_numbers.append(paragraph_number)
                    break
        if matched_numbers:
            row["paragraph_number"] = matched_numbers[0]
        remapped.append(row)
    return remapped


router = APIRouter(prefix="/rewrite", tags=["rewrite-workspace"])

_preview_docx_lock_guard = threading.Lock()
_preview_docx_locks: dict[str, threading.RLock] = {}


def _preview_docx_lock(run_id: str) -> threading.RLock:
    with _preview_docx_lock_guard:
        return _preview_docx_locks.setdefault(run_id, threading.RLock())

def _preview_docx_path(report_dir: Path, run_id: str) -> Path:
    return report_dir / run_id / "rewrite-preview.docx"


def _session_publication_template_path(session: RewriteSession) -> Path | None:
    """Return the uploaded publication template when it is a usable .docx for styled export."""
    meta = session.meta or {}
    raw = str(meta.get("publication_template_path") or "").strip()
    if not raw:
        return None
    path = Path(raw)
    if path.is_file() and path.suffix.lower() == ".docx":
        return path
    return None


def _ensure_template_section_keys(session: RewriteSession) -> list[str]:
    """Populate template heading keys on conversion sessions (no hard-coded titles)."""
    meta = session.meta if isinstance(session.meta, dict) else {}
    existing = [
        str(item or "").strip().lower()
        for item in list(meta.get("template_section_keys") or [])
        if str(item or "").strip()
    ]
    if existing:
        return existing
    template_path = _session_publication_template_path(session)
    if template_path is None:
        return []
    try:
        from docx import Document

        keys: list[str] = []
        seen: set[str] = set()
        document = Document(str(template_path))
        for paragraph in document.paragraphs:
            style_name = str(getattr(getattr(paragraph, "style", None), "name", "") or "")
            text = re.sub(r"\s+", " ", str(paragraph.text or "")).strip()
            if not text:
                continue
            if not style_name.lower().startswith("heading"):
                continue
            key = re.sub(r"^\d+(?:\.\d+)*\.?\s*", "", text.lower()).rstrip(":").strip()
            key = key.replace("&", " and ")
            key = re.sub(r"\s+", " ", key).strip()
            if not key or key in seen:
                continue
            seen.add(key)
            keys.append(key)
        if "title page" not in seen:
            keys.insert(0, "title page")
        meta["template_section_keys"] = keys
        session.meta = meta
        return keys
    except Exception:
        logger.exception("Could not read template section keys from %s", template_path)
        return []


def _session_manuscript_docx_path(session: RewriteSession) -> Path | None:
    """Return the original manuscript .docx used for high-fidelity table cloning."""
    meta = session.meta or {}
    candidates = [
        str(meta.get("manuscript_source_path") or "").strip(),
        str(meta.get("source_path") or "").strip(),
        str(meta.get("uploaded_document_path") or "").strip(),
    ]
    for raw in candidates:
        if not raw:
            continue
        path = Path(raw)
        if path.is_file() and path.suffix.lower() == ".docx":
            return path
    # Existing sessions: recover from uploads/{run_id}.docx
    run_id = str(getattr(session, "run_id", "") or meta.get("run_id") or "").strip()
    if run_id:
        uploads = Path(__file__).resolve().parent / "uploads"
        for path in sorted(uploads.glob(f"{run_id}.*")):
            if path.is_file() and path.suffix.lower() == ".docx":
                return path
    return None


def _export_session_preview_docx(session: RewriteSession, output_path: Path) -> Path:
    """Serialize preview_document into DOCX, preferring the publication template's styles."""
    return export_preview_to_docx(
        session.ensure_preview(),
        output_path,
        template_path=_session_publication_template_path(session),
        source_docx_path=_session_manuscript_docx_path(session),
    )


def _is_template_conversion_session(session: RewriteSession) -> bool:
    """Manuscript→publication conversion sessions must never reset DOCX from the raw upload."""
    meta = session.meta or {}
    return (
        str(meta.get("conversion_mode") or "") == "manuscript_to_publication"
        or bool(meta.get("template_aligned"))
        or bool(str(meta.get("publication_template_path") or "").strip())
    )


def _analysis_evidence_dir(upload_dir: Path, run_id: str) -> Path:
    return upload_dir.parent / "evidence" / run_id


def _resolve_rewrite_evidence_dir(upload_dir: Path, report_dir: Path, run_id: str) -> Path:
    """Reuse checklist analysis images when available to avoid re-extracting every asset."""
    analysis_evidence = _analysis_evidence_dir(upload_dir, run_id)
    if analysis_evidence.is_dir():
        return analysis_evidence
    evidence_dir = report_dir / run_id / "rewrite_evidence"
    evidence_dir.mkdir(parents=True, exist_ok=True)
    return evidence_dir


def _preview_pdf_path(report_dir: Path, run_id: str) -> Path:
    return report_dir / run_id / "rewrite-preview.pdf"


def _source_pdf_cache_path(report_dir: Path, run_id: str) -> Path:
    return report_dir / run_id / "source-preview.pdf"


def _pdf_converter_available() -> bool:
    from document_reader import pdf_converter_available

    return pdf_converter_available()


def _invalidate_preview_pdf_cache(report_dir: Path, run_id: str) -> None:
    pdf_path = _preview_pdf_path(report_dir, run_id)
    with contextlib.suppress(Exception):
        if pdf_path.is_file():
            pdf_path.unlink()


def _ensure_source_pdf(
    *,
    report_dir: Path,
    run_id: str,
    source_path: Path,
) -> tuple[Path | None, str | None]:
    """Return a PDF for the original uploaded document (cached)."""
    from document_reader import convert_docx_to_pdf, preview_pdf_is_usable

    if source_path.suffix.lower() == ".pdf" and source_path.is_file():
        return source_path, None
    if source_path.suffix.lower() != ".docx" or not source_path.is_file():
        return None, "Original document is not available as PDF."

    cache_path = _source_pdf_cache_path(report_dir, run_id)
    source_mtime = source_path.stat().st_mtime
    if cache_path.is_file() and cache_path.stat().st_mtime >= source_mtime:
        if preview_pdf_is_usable(cache_path):
            return cache_path, None
        with contextlib.suppress(Exception):
            cache_path.unlink()

    if not _pdf_converter_available():
        return None, "Install LibreOffice or Microsoft Word to enable PDF preview."

    logger.info("Converting original DOCX to PDF for run %s", run_id)
    converted = convert_docx_to_pdf(source_path)
    if not converted or not Path(converted).is_file():
        return None, "Could not convert original DOCX to PDF."
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        if Path(converted).resolve() != cache_path.resolve():
            shutil.copy2(converted, cache_path)
        else:
            cache_path = Path(converted)
    except Exception:
        cache_path = Path(converted)

    if not preview_pdf_is_usable(cache_path):
        # Image-heavy SOPs can fail the text sample check; still serve a real PDF.
        if cache_path.is_file() and cache_path.stat().st_size > 20_000:
            return cache_path, None
        return None, "Could not generate a usable source PDF."
    return cache_path, None


def _ensure_preview_pdf(
    session: RewriteSession,
    *,
    report_dir: Path,
    source_path: Path | None = None,
    force_refresh: bool = False,
) -> tuple[Path | None, str | None]:
    """Return the review PDF for this session.

    PDF uploads use the dedicated pdf_review reflow pipeline (never patch page
    coordinates; never DOCX→PDF). Native DOCX uploads keep the existing
    DOCX→PDF converter path unchanged.

    Template conversion sessions always convert the template-styled rewrite DOCX,
    even when the manuscript upload was a PDF.
    """
    from document_reader import convert_docx_to_pdf, preview_pdf_is_usable

    run_dir = report_dir / session.run_id
    run_dir.mkdir(parents=True, exist_ok=True)

    pdf_path = _preview_pdf_path(report_dir, session.run_id)
    preview_token = int(len(session.accepted_changes or []))
    cached_token = int((session.meta or {}).get("preview_pdf_token", -1) or -1)
    source = Path(source_path) if source_path else None
    conversion_session = _is_template_conversion_session(session)

    # --- Dedicated PDF review pipeline (independent of DOCX) ---
    # Skip for manuscript→template conversion: Preview must show the rewritten
    # publication document (template styles), not the original PDF layout.
    if (
        not conversion_session
        and source is not None
        and source.suffix.lower() == ".pdf"
        and source.is_file()
    ):
        if force_refresh:
            _invalidate_preview_pdf_cache(report_dir, session.run_id)
        if (
            not force_refresh
            and pdf_path.is_file()
            and cached_token == preview_token
            and pdf_path.stat().st_size > 1024
        ):
            return pdf_path, None
        try:
            from rewrite_engine.pdf_review import render_pdf_review

            logger.info(
                "Rendering PDF review via pdf_review pipeline session=%s accepted=%s",
                session.session_id,
                preview_token,
            )
            rendered = render_pdf_review(
                source_pdf=source,
                report_dir=report_dir,
                run_id=session.run_id,
                output_pdf=pdf_path,
                accepted_changes=list(session.accepted_changes or []),
            )
            session.meta = dict(session.meta or {})
            session.meta["preview_pdf_token"] = preview_token
            session.meta["preview_pdf_pipeline"] = "pdf_review_reflow"
            session.meta.pop("preview_pdf_error", None)
            if rendered and Path(rendered).is_file():
                return Path(rendered), None
            raise RuntimeError("PDF review render produced no file.")
        except Exception as exc:
            logger.exception("PDF review pipeline failed for session %s", session.session_id)
            # Keep the Review panel usable: fall back to the original PDF so the
            # pane is never an empty gray box while generation fails.
            try:
                import shutil

                pdf_path.parent.mkdir(parents=True, exist_ok=True)
                if source.resolve() != pdf_path.resolve():
                    shutil.copy2(source, pdf_path)
                session.meta = dict(session.meta or {})
                session.meta["preview_pdf_token"] = preview_token
                session.meta["preview_pdf_pipeline"] = "pdf_source_fallback"
                session.meta["preview_pdf_error"] = (
                    f"PDF review reflow failed ({exc}). Showing original layout; "
                    "accepted edits may not appear until reflow succeeds."
                )
                if pdf_path.is_file() and pdf_path.stat().st_size > 1024:
                    return pdf_path, None
            except Exception:
                logger.exception(
                    "Could not fall back to source PDF for session %s", session.session_id
                )
            return None, f"PDF review render failed: {exc}"

    # --- Existing DOCX → PDF path (unchanged behavior for DOCX uploads) ---
    # Also used for template conversion previews (manuscript may be PDF or DOCX).
    docx_path = _preview_docx_path(report_dir, session.run_id)

    if conversion_session and (not docx_path.is_file() or force_refresh):
        try:
            _export_session_preview_docx(session, docx_path)
            session.meta = dict(session.meta or {})
            session.meta["preview_docx_path"] = str(docx_path.resolve())
            session.meta["preview_applied_count"] = len(session.accepted_changes or [])
        except Exception:
            logger.exception(
                "Could not rebuild template-styled preview DOCX for session %s",
                session.session_id,
            )

    if not docx_path.is_file():
        logger.warning("PDF preview requested but DOCX missing for run %s", session.run_id)
        return None, "Working preview DOCX was not found."

    docx_mtime = docx_path.stat().st_mtime
    if force_refresh:
        _invalidate_preview_pdf_cache(report_dir, session.run_id)
    if (
        not force_refresh
        and pdf_path.is_file()
        and pdf_path.stat().st_mtime >= docx_mtime
        and cached_token == preview_token
    ):
        if preview_pdf_is_usable(pdf_path, source_path):
            logger.info(
                "Serving cached PDF preview for session %s (%s bytes)",
                session.session_id,
                pdf_path.stat().st_size,
            )
            return pdf_path, None
        logger.warning("Cached PDF preview failed quality check for session %s; regenerating", session.session_id)
        pdf_path.unlink(missing_ok=True)

    if not _pdf_converter_available():
        logger.warning("PDF converter unavailable for session %s", session.session_id)
        return None, "Install LibreOffice or Microsoft Word to enable PDF preview."

    logger.info("Converting rewrite-preview.docx to PDF for session %s", session.session_id)
    snapshot_path = docx_path.with_suffix(".snapshot.docx")
    with _preview_docx_lock(session.run_id):
        shutil.copy2(docx_path, snapshot_path)
    try:
        converted = convert_docx_to_pdf(snapshot_path, prefer_speed=True)
    finally:
        with contextlib.suppress(Exception):
            snapshot_path.unlink(missing_ok=True)
    if not converted or not Path(converted).is_file():
        logger.error("PDF conversion failed and no cached PDF for session %s", session.session_id)
        return None, "Install LibreOffice or Microsoft Word to enable PDF preview."

    try:
        if Path(converted).resolve() != pdf_path.resolve():
            shutil.copy2(converted, pdf_path)
    except Exception:
        pdf_path = Path(converted)

    if not preview_pdf_is_usable(pdf_path, source_path):
        logger.error("Generated PDF preview failed quality check for session %s", session.session_id)
        with contextlib.suppress(Exception):
            pdf_path.unlink(missing_ok=True)
        return None, "Could not generate a structured PDF preview from the working DOCX."

    logger.info(
        "Generated PDF preview for session %s (%s bytes)",
        session.session_id,
        pdf_path.stat().st_size if pdf_path.is_file() else 0,
    )
    session.meta = dict(session.meta or {})
    session.meta["preview_pdf_token"] = preview_token
    session.meta["preview_pdf_pipeline"] = (
        "template_docx_convert" if conversion_session else "docx_convert"
    )
    return pdf_path, None


def _cached_preview_pdf_ready(
    session: RewriteSession,
    *,
    report_dir: Path,
    source_path: Path | None = None,
) -> tuple[bool, str | None]:
    """Return whether a cached PDF matches the current accepted state (no conversion)."""
    from document_reader import preview_pdf_is_usable

    pdf_path = _preview_pdf_path(report_dir, session.run_id)
    if not pdf_path.is_file():
        return False, None

    preview_token = int(len(session.accepted_changes or []))
    cached_token = int((session.meta or {}).get("preview_pdf_token", -1) or -1)
    if cached_token != preview_token:
        return False, None

    # PDF review pipeline: token match + non-empty file is enough.
    # Template conversion always goes through the rewrite DOCX → PDF path.
    if (
        source_path
        and Path(source_path).suffix.lower() == ".pdf"
        and not _is_template_conversion_session(session)
    ):
        return pdf_path.stat().st_size > 1024, None

    docx_path = _preview_docx_path(report_dir, session.run_id)
    if not docx_path.is_file():
        return False, None
    if pdf_path.stat().st_mtime < docx_path.stat().st_mtime:
        return False, None
    if not preview_pdf_is_usable(pdf_path, source_path):
        return False, None
    return True, None


def _sync_preview_docx_from_source(
    *,
    session: RewriteSession,
    source_path: Path,
    report_dir: Path,
) -> Path:
    docx_path = _preview_docx_path(report_dir, session.run_id)
    ensure_preview_docx_copy(source_path, docx_path, force=True)
    session.meta = dict(session.meta or {})
    session.meta["preview_docx_path"] = str(docx_path.resolve())
    session.meta["preview_applied_count"] = 0
    return docx_path


def _ensure_working_preview_docx(
    *,
    session: RewriteSession,
    report_dir: Path,
    uploaded_document_path,
    source_docx_for_apply,
) -> Path:
    """Ensure the working DOCX matches all accepted changes (single source of truth)."""
    with _preview_docx_lock(session.run_id):
        return _ensure_working_preview_docx_unlocked(
            session=session,
            report_dir=report_dir,
            uploaded_document_path=uploaded_document_path,
            source_docx_for_apply=source_docx_for_apply,
        )


def _ensure_working_preview_docx_unlocked(
    *,
    session: RewriteSession,
    report_dir: Path,
    uploaded_document_path,
    source_docx_for_apply,
) -> Path:
    """Ensure the working DOCX matches all accepted changes (single source of truth)."""
    docx_path = _preview_docx_path(report_dir, session.run_id)

    # Conversion workspace: always rebuild from preview_document + publication template.
    # Never copy the uploaded manuscript over the template-styled rewrite.
    if _is_template_conversion_session(session):
        accepted_count = len(session.accepted_changes or [])
        applied_count = int((session.meta or {}).get("preview_applied_count", 0) or 0)
        if (
            docx_path.is_file()
            and applied_count == accepted_count
            and (session.meta or {}).get("preview_docx_path")
        ):
            return docx_path
        _export_session_preview_docx(session, docx_path)
        session.meta = dict(session.meta or {})
        session.meta["preview_docx_path"] = str(docx_path.resolve())
        session.meta["preview_applied_count"] = accepted_count
        return docx_path

    accepted_count = len(session.accepted_changes or [])
    applied_count = int((session.meta or {}).get("preview_applied_count", 0) or 0)

    source_path = uploaded_document_path(session.run_id)
    apply_source = source_docx_for_apply(source_path, session.run_id)
    numbering_corrupt = docx_path.is_file() and preview_numbering_is_corrupt(docx_path, apply_source)

    if numbering_corrupt:
        ensure_preview_docx_copy(apply_source, docx_path, force=True)
        applied_count = 0
        session.meta = dict(session.meta or {})
        session.meta["preview_applied_count"] = 0
        session.meta["preview_docx_path"] = str(docx_path.resolve())

    if (
        docx_path.is_file()
        and applied_count == accepted_count
        and (session.meta or {}).get("preview_docx_path")
        and not numbering_corrupt
    ):
        return docx_path

    if not docx_path.is_file():
        ensure_preview_docx_copy(apply_source, docx_path, force=True)
        applied_count = 0
        session.meta = dict(session.meta or {})
        session.meta["preview_docx_path"] = str(docx_path.resolve())
        session.meta["preview_applied_count"] = 0

    if (
        docx_path.is_file()
        and applied_count + 1 == accepted_count
        and session.accepted_changes
    ):
        try:
            apply_suggestion_to_docx(docx_path, session.accepted_changes[-1])
            session.meta["preview_applied_count"] = accepted_count
            return docx_path
        except Exception as exc:
            logger.warning("Incremental DOCX apply failed; rebuilding preview DOCX: %s", exc)
            ensure_preview_docx_copy(apply_source, docx_path, force=True)
            applied_count = 0

    if applied_count != accepted_count:
        ensure_preview_docx_copy(apply_source, docx_path, force=not docx_path.is_file())
        session.meta = dict(session.meta or {})
        session.meta["preview_docx_path"] = str(docx_path.resolve())
        for suggestion in session.accepted_changes or []:
            try:
                apply_suggestion_to_docx(docx_path, suggestion)
            except Exception as exc:
                logger.warning(
                    "Could not replay accepted suggestion %s onto preview DOCX: %s",
                    suggestion.get("suggestion_id"),
                    exc,
                )
        session.meta["preview_applied_count"] = accepted_count

    return docx_path


def _preview_html_cache_path(report_dir: Path, run_id: str) -> Path:
    return report_dir / run_id / "rewrite-preview-v3.html"


def _optimizer_mount_from_path(path: str) -> str:
    """Resolve /optimizer vs /api/optimizer from the incoming request path."""
    value = str(path or "")
    if "/api/optimizer" in value:
        return "/api/optimizer"
    return "/optimizer"


def _rewrite_html_mount_prefix(html: str, mount_prefix: str) -> str:
    """Rewrite baked /optimizer/... asset URLs to the active mount prefix."""
    content = str(html or "")
    mount = str(mount_prefix or "/optimizer").rstrip("/") or "/optimizer"
    if mount == "/optimizer":
        return content
    return content.replace("/optimizer/", f"{mount}/")


def _wrap_preview_html_document(fragment: str, *, embedded: bool, mount_prefix: str = "/optimizer") -> str:
    body = str(fragment or "").strip()
    if not body:
        return ""
    if not embedded:
        return body
    mount = str(mount_prefix or "/optimizer").rstrip("/") or "/optimizer"
    return (
        "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
        "<title>Document preview</title>"
        f"<link rel=\"stylesheet\" href=\"{mount}/static/css/docx_preview.css?v=gxp-word-viewer-5\">"
        f"<link rel=\"stylesheet\" href=\"{mount}/static/css/word_viewer.css?v=gxp-word-viewer-5\">"
        "</head><body>"
        "<div class=\"word-viewer-root\" id=\"wordViewerRoot\">"
        "<div class=\"word-viewer-status\" id=\"wordViewerStatus\" hidden></div>"
        "<div class=\"word-viewer-stage-wrap\" id=\"wordViewerStageWrap\">"
        "<div class=\"word-viewer-stage\" id=\"wordViewerStage\">"
        f"{body}"
        "</div></div></div>"
        f"<script src=\"{mount}/static/js/docx_viewer.js?v=gxp-word-viewer-5\"></script>"
        "</body></html>"
    )


def _source_html_cache_path(report_dir: Path, run_id: str) -> Path:
    return report_dir / run_id / "source-preview-v3.html"


def _get_or_render_source_html(
    session: RewriteSession,
    *,
    report_dir: Path,
    uploaded_document_path,
    source_docx_for_apply,
    embedded: bool,
    mount_prefix: str = "/optimizer",
) -> str:
    source_path = uploaded_document_path(session.run_id)
    apply_source = source_docx_for_apply(source_path, session.run_id)
    if apply_source.suffix.lower() != ".docx" or not apply_source.is_file():
        raise FileNotFoundError("Original DOCX source is not available for this session.")
    cache_path = _source_html_cache_path(report_dir, session.run_id)
    docx_mtime = apply_source.stat().st_mtime
    if embedded and cache_path.is_file() and cache_path.stat().st_mtime >= docx_mtime:
        return _rewrite_html_mount_prefix(cache_path.read_text(encoding="utf-8"), mount_prefix)
    media_dir, media_prefix = _preview_media_context(session, report_dir, mount_prefix=mount_prefix)
    fragment = render_docx_preview_html(
        apply_source,
        media_dir=media_dir,
        media_url_prefix=media_prefix,
    )
    html = _wrap_preview_html_document(fragment, embedded=embedded, mount_prefix=mount_prefix)
    if embedded and html:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        # Cache with canonical /optimizer prefix; rewrite on serve for /api mounts.
        cache_html = _rewrite_html_mount_prefix(html, "/optimizer") if mount_prefix != "/optimizer" else html
        cache_path.write_text(cache_html, encoding="utf-8")
    return html


def _get_or_render_preview_html(
    session: RewriteSession,
    *,
    report_dir: Path,
    uploaded_document_path,
    source_docx_for_apply,
    embedded: bool,
    mount_prefix: str = "/optimizer",
) -> str:
    docx_path = _ensure_working_preview_docx(
        session=session,
        report_dir=report_dir,
        uploaded_document_path=uploaded_document_path,
        source_docx_for_apply=source_docx_for_apply,
    )
    media_dir, media_prefix = _preview_media_context(session, report_dir, mount_prefix=mount_prefix)
    preview_token = int(len(session.accepted_changes or []))
    cache_path = _preview_html_cache_path(report_dir, session.run_id)
    docx_mtime = docx_path.stat().st_mtime if docx_path.is_file() else 0.0
    cached_token = int((session.meta or {}).get("preview_html_token", -1) or -1)
    if (
        embedded
        and cache_path.is_file()
        and cache_path.stat().st_mtime >= docx_mtime
        and cached_token == preview_token
    ):
        return _rewrite_html_mount_prefix(cache_path.read_text(encoding="utf-8"), mount_prefix)

    fragment = render_docx_preview_html(
        docx_path,
        media_dir=media_dir,
        media_url_prefix=media_prefix,
    )
    html = _wrap_preview_html_document(fragment, embedded=embedded, mount_prefix=mount_prefix)
    if embedded and html:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_html = _rewrite_html_mount_prefix(html, "/optimizer") if mount_prefix != "/optimizer" else html
        cache_path.write_text(cache_html, encoding="utf-8")
        session.meta = dict(session.meta or {})
        session.meta["preview_html_token"] = preview_token
    return html


def _preview_media_dir(report_dir: Path, run_id: str) -> Path:
    return report_dir / run_id / "preview_media"


def _preview_media_context(
    session: RewriteSession,
    report_dir: Path,
    *,
    mount_prefix: str = "/optimizer",
) -> tuple[Path, str]:
    media_dir = _preview_media_dir(report_dir, session.run_id)
    mount = str(mount_prefix or "/optimizer").rstrip("/") or "/optimizer"
    url_prefix = f"{mount}/rewrite/session/{session.session_id}/preview/media"
    return media_dir, url_prefix


def _cached_image_response(path: Path, *, filename: str) -> FileResponse:
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Asset not found.")
    suffix = path.suffix.lower()
    media_type = {
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
        ".gif": "image/gif",
        ".bmp": "image/bmp",
        ".webp": "image/webp",
    }.get(suffix, "application/octet-stream")
    return FileResponse(
        str(path),
        media_type=media_type,
        filename=filename,
        headers={"Cache-Control": "private, max-age=3600"},
    )


def _file_download_response(
    path: Path,
    *,
    media_type: str,
    filename: str,
    log_label: str,
    disposition: str = "attachment",
) -> FileResponse:
    if not path.is_file():
        logger.error("%s missing file: %s", log_label, path)
        raise HTTPException(status_code=404, detail=f"File not found: {filename}")
    logger.info("%s serving %s (%s bytes)", log_label, path, path.stat().st_size)
    safe_disposition = "inline" if str(disposition).strip().lower() == "inline" else "attachment"
    return FileResponse(
        str(path),
        media_type=media_type,
        filename=filename,
        headers={"Content-Disposition": f'{safe_disposition}; filename="{filename}"'},
    )


def _changed_paragraph_ids_for_suggestion(suggestion: dict[str, Any]) -> list[str]:
    ids: list[str] = []
    target = str(suggestion.get("target_paragraph_id") or suggestion.get("paragraph_id") or "").strip()
    if target:
        ids.append(target)
    for item in suggestion.get("merge_paragraph_ids") or []:
        value = str(item).strip()
        if value and value not in ids:
            ids.append(value)
    return ids


def _page_numbers_for_paragraph_ids(session: RewriteSession, paragraph_ids: list[str]) -> list[int]:
    lookup = {str(item) for item in paragraph_ids if str(item).strip()}
    pages: list[int] = []
    for paragraph in session.original_document.get("paragraphs") or []:
        paragraph_id = str(paragraph.get("paragraph_id") or "")
        if paragraph_id not in lookup:
            continue
        page = int(paragraph.get("page_number", 0) or 0)
        if page > 0:
            pages.append(page)
    return sorted(set(pages))


_OUTLINE_NUMBER_RE = re.compile(r"^\s*(\d+(?:\.\d+)*)(?:\.|\))?\s*(.*)$")
_OUTLINE_DATE_TIME_RE = re.compile(
    r"^(?:\d{1,2}[/-]\d{1,2}[/-]\d{2,4}(?:\s+\d{1,2}:\d{2}(?::\d{2})?)?|"
    r"\d{1,2}-[A-Za-z]{3,9}-\d{2,4}(?:\s+\d{1,2}:\d{2}(?::\d{2})?)?|"
    r"\d{1,2}:\d{2}(?::\d{2})?)$"
)
_OUTLINE_DATE_PREFIX_RE = re.compile(
    r"^(?:\d{1,2}[/-]\d{1,2}[/-]\d{2,4}\b|\d{1,2}-[A-Za-z]{3,9}-\d{2,4}\b)"
)
# PDF multi-column noise often inserts list markers (a./b./c.) between a bare
# section number ("3.0") and its title ("RESPONSIBILITY").
_OUTLINE_LIST_MARKER_RE = re.compile(
    r"^(?:[a-z]|[ivxlcdm]+)[.)]?$|^\([a-zivxlcdm]+\)$",
    re.IGNORECASE,
)
_OUTLINE_TOC_LEADER_RE = re.compile(r"\.{2,}\s*\d+\s*$|\t+\d+\s*$")


def _outline_level_from_number(number: str) -> int:
    clean = str(number or "").strip().strip(".")
    if not clean:
        return 1
    parts = [part for part in clean.split(".") if part]
    # SOP-style "1.0" / "10.0" are top-level section markers, not depth-2.
    if len(parts) >= 2 and parts[-1] == "0":
        return 1
    return max(1, len(parts))


def _is_top_level_section_number(number: str) -> bool:
    clean = str(number or "").strip().strip(".")
    if not clean:
        return False
    parts = [part for part in clean.split(".") if part]
    if not parts or any(not part.isdigit() for part in parts):
        return False
    if any(len(part) > 3 for part in parts):
        return False
    if int(parts[0]) > 99:
        return False
    if len(parts) == 1:
        return True
    return len(parts) == 2 and parts[1] == "0"


def _is_plausible_section_number(number: str) -> bool:
    clean = str(number or "").strip().strip(".")
    if not clean:
        return True
    parts = [part for part in clean.split(".") if part]
    if not parts or any(not part.isdigit() for part in parts):
        return False
    # Reject document IDs / revision codes such as "243731".
    if any(len(part) > 3 for part in parts):
        return False
    if int(parts[0]) > 99:
        return False
    return True


def _looks_like_bibliographic_heading(text: str) -> bool:
    """Reject numbered bibliography / citation lines mistaken for section headings."""
    value = re.sub(r"\s+", " ", str(text or "")).strip()
    if not value:
        return False
    # "Edelson DP, Churpek MM, Carey..." or "Reimers N, Gurevych I. Sentence..."
    if re.match(r"^[A-Z][A-Za-z'\-]+(?:\s+[A-Z]{1,3}\.?){0,4},\s+[A-Z]", value):
        return True
    # "Williams B. The National Early Warning Score..."
    if re.match(r"^[A-Z][A-Za-z'\-]+\s+[A-Z]\.\s+[A-Z]", value):
        return True
    # GitHub / package citation leftovers: "MinishLab/model2vec: Fast ..."
    if re.match(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+", value):
        return True
    if re.search(r"\bet\s+al\b", value, re.I) and re.search(r"[,;]\s|\d{4}|https?://|doi\b", value, re.I):
        return True
    if re.search(r"\b(arxiv|medrxiv|doi:|http://|https://)\b", value, re.I):
        return True
    # Author + initials dense citation: many uppercase initials
    initials = len(re.findall(r"\b[A-Z]{1,3}\b", value))
    if initials >= 3 and ("," in value or " et al" in value.lower()):
        return True
    return False


def _looks_like_figure_panel_heading(text: str) -> bool:
    """Reject figure panel dumps like 'A B C' or acronym grids."""
    value = re.sub(r"\s+", " ", str(text or "")).strip()
    if not value:
        return False
    tokens = value.split()
    if not tokens:
        return False
    if all(re.fullmatch(r"[A-Z]", token) for token in tokens) and len(tokens) <= 8:
        return True
    if all(re.fullmatch(r"[A-Z0-9][A-Z0-9\-]{0,12}", token) for token in tokens) and len(tokens) <= 4:
        # Acronym-only labels (e.g. "DEWS XGB-EWS") are not manuscript sections.
        if value.upper() == value and value.lower() not in {
            "summary",
            "background",
            "methods",
            "method",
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
        }:
            return True
    return False


def _looks_like_section_title(heading: str, *, is_style_heading: bool) -> bool:
    text = re.sub(r"\s+", " ", str(heading or "")).strip()
    if not text:
        return False
    low = text.lower()
    if re.search(r"\brefer header\b|\beffective date\b|\bpage \d+\s+of\b|\bexport date\b", low):
        return False
    if _looks_like_bibliographic_heading(text) or _looks_like_figure_panel_heading(text):
        return False
    if is_style_heading:
        # Style/PDF heading flags can still point at figure leftovers — drop those.
        if _looks_like_figure_panel_heading(text):
            return False
        return True
    # Body/prose lines often start lowercase ("10 years...") or are very long.
    if text[0].islower():
        return False
    if len(text) > 160:
        return False
    return True


def _heading_level_from_style(style_name: str) -> int:
    text = str(style_name or "").strip().lower()
    match = re.search(r"heading\s*([1-9][0-9]?)", text)
    if match:
        return max(1, min(9, int(match.group(1))))
    return 0


def _sanitize_outline_heading(value: str) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    text = text.strip("-:;,.")
    text = text.strip()
    if not text:
        return ""
    if _OUTLINE_DATE_TIME_RE.match(text):
        return ""
    if _OUTLINE_DATE_PREFIX_RE.match(text):
        return ""
    low = text.lower()
    if re.search(r"\d{1,2}:\d{2}(?::\d{2})?", text):
        return ""
    if re.search(r"\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\b", low) and re.search(
        r"\d{2,4}", text
    ):
        return ""
    # Reject OCR/navigation fragments such as "/ ate" or "- 6 / x".
    if text.startswith("/") or (text.startswith("-") and re.search(r"\d", text)):
        return ""
    if re.fullmatch(r"[/\\|-].*", text):
        return ""
    if low in {"export date", "review date", "effective date", "print date"}:
        return ""
    # Keep headings textual; pure numbers/timestamps are navigation noise.
    if not re.search(r"[A-Za-z]", text):
        return ""
    return text


def _looks_like_toc_outline_text(text: str) -> bool:
    value = re.sub(r"\s+", " ", str(text or "")).strip()
    if not value:
        return False
    if _OUTLINE_TOC_LEADER_RE.search(value):
        return True
    try:
        from content_filters import _line_looks_like_toc_entry

        return bool(_line_looks_like_toc_entry(value))
    except Exception:
        return False


def _looks_like_split_section_title(text: str) -> bool:
    """True when text is a likely section title paired with a bare number paragraph."""
    raw = re.sub(r"\s+", " ", str(text or "")).strip()
    cleaned = _sanitize_outline_heading(raw)
    if not cleaned:
        return False
    if _looks_like_toc_outline_text(cleaned) or _looks_like_toc_outline_text(raw):
        return False
    if _OUTLINE_LIST_MARKER_RE.match(cleaned) or len(cleaned) < 3:
        return False
    # Body leftovers from multi-column PDF reads often end with sentence punctuation.
    # Sanitize strips trailing periods, so check the raw string first.
    if raw.endswith((".", "!", "?")) and not cleaned.isupper():
        return False
    if cleaned.endswith((".", "!", "?")) and not cleaned.isupper():
        return False
    if len(cleaned) > 80:
        return False
    letters = re.sub(r"[^A-Za-z]", "", cleaned)
    words = cleaned.split()
    if letters and letters.isupper() and len(words) <= 10:
        return True
    if not raw.endswith((".", "!", "?")) and len(words) <= 6 and cleaned[0].isupper():
        return _looks_like_section_title(cleaned, is_style_heading=False)
    return False


def _find_split_outline_heading(
    paragraphs: list[dict[str, Any]],
    index: int,
) -> tuple[str, dict[str, Any]] | None:
    """Pair a bare number para ("3.0") with a later title ("RESPONSIBILITY").

    PDF column extraction can insert list markers / scope leftovers between them.
    Prefer anchoring the outline node on the title paragraph so prior body text
    stays with the previous section.
    """
    number_only_re = re.compile(r"^\s*(\d+(?:\.\d+)*)(?:\.|\))?\s*$")
    fallback: tuple[str, dict[str, Any]] | None = None
    for look in range(index + 1, min(index + 12, len(paragraphs))):
        next_para = paragraphs[look]
        next_text = re.sub(r"\s+", " ", str(next_para.get("text") or "")).strip()
        if not next_text:
            continue
        if _OUTLINE_LIST_MARKER_RE.match(next_text):
            continue
        if number_only_re.match(next_text):
            break
        numbered = _OUTLINE_NUMBER_RE.match(next_text)
        if numbered and str(numbered.group(2) or "").strip():
            # Hit the next real numbered heading (e.g. "3.1.Deviation").
            break
        if _looks_like_toc_outline_text(next_text):
            continue
        if not _looks_like_split_section_title(next_text):
            continue
        cleaned = _sanitize_outline_heading(next_text)
        letters = re.sub(r"[^A-Za-z]", "", cleaned)
        # SOP section titles are typically ALL CAPS ("SCOPE", "RESPONSIBILITY").
        if letters and letters.isupper():
            return next_text, next_para
        if fallback is None:
            fallback = (next_text, next_para)
    return fallback


def _outline_display_fields(
    paragraph: dict[str, Any],
    *,
    trailing_heading: str | None = None,
) -> tuple[str, str, str] | None:
    """Return (number, heading, source_text) exactly as represented in the source paragraph."""
    text = re.sub(r"\s+", " ", str(paragraph.get("text") or "")).strip()
    if not text:
        return None
    if _looks_like_toc_outline_text(text):
        return None
    style_name = str(paragraph.get("style_name") or "")
    style_level = _heading_level_from_style(style_name)
    is_style_heading = bool(paragraph.get("is_heading")) or style_level > 0
    number_label = str(paragraph.get("number_label") or paragraph.get("list_label") or "").strip().strip(".")
    number_match = _OUTLINE_NUMBER_RE.match(text)
    trailing = re.sub(r"\s+", " ", str(trailing_heading or "")).strip()

    number = ""
    heading = text
    source_text = text
    if number_match:
        number = str(number_match.group(1) or "").strip().strip(".")
        rest = str(number_match.group(2) or "").strip()
        cleaned_rest = _sanitize_outline_heading(rest) if rest else ""
        cleaned_trailing = _sanitize_outline_heading(trailing) if trailing else ""
        if cleaned_rest:
            heading = cleaned_rest
            source_text = text
        elif cleaned_trailing:
            # Split heading lines: "6." then "Update" on the next paragraph.
            heading = cleaned_trailing
            source_text = f"{number} {heading}".strip()
        elif is_style_heading and rest:
            # Keep styled headings only when sanitize can recover readable text.
            heading = _sanitize_outline_heading(text)
            if not heading:
                return None
            source_text = text
        else:
            # Reject numbered OCR/navigation noise such as "6 / ate".
            return None
    elif number_label and is_style_heading:
        number = number_label
        heading = _sanitize_outline_heading(text) or text
        source_text = f"{number} {heading}".strip() if number else heading
    elif is_style_heading:
        heading = _sanitize_outline_heading(text) or text
        source_text = text
    else:
        return None

    heading = re.sub(r"\s+", " ", str(heading or "")).strip()
    if not heading:
        return None
    if number and not _is_plausible_section_number(number):
        return None
    if not _looks_like_section_title(heading, is_style_heading=is_style_heading):
        return None
    return number, heading, source_text


def _outline_source_paragraphs(session: RewriteSession) -> list[dict[str, Any]]:
    """Prefer original uploaded paragraphs so outline matches the middle-panel source document."""
    original = getattr(session, "original_document", None) or {}
    original_paras = list((original or {}).get("paragraphs") or [])
    if original_paras:
        return original_paras
    return list((session.ensure_preview().get("paragraphs") or []))


def _infer_document_type(session: RewriteSession, section_text: str) -> str:
    filename = str(session.filename or "").lower()
    haystack = f"{filename}\n{section_text}".lower()
    mapping = [
        ("sop", "SOP"),
        ("urs", "URS"),
        ("protocol", "Protocol"),
        ("manuscript", "Manuscript"),
        ("publication", "Publication"),
        ("validation", "Validation Report"),
        ("specification", "Specification"),
        ("work instruction", "Work Instruction"),
        ("policy", "Policy"),
        ("quality", "Quality Document"),
    ]
    for needle, label in mapping:
        if needle in haystack:
            return label
    return "Unknown"


def _section_content_hash(section_id: str, heading: str, blocks: list[dict[str, Any]]) -> str:
    text = "\n".join(
        [
            str(section_id or ""),
            str(heading or ""),
            *[
                f"{str(item.get('paragraph_id') or '')}|{str(item.get('block_type') or '')}|{str(item.get('text') or '')}"
                for item in (blocks or [])
            ],
        ]
    )
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


def _section_neighbors(nodes: list[dict[str, Any]], section_id: str) -> tuple[str, str]:
    idx = next((i for i, node in enumerate(nodes) if str(node.get("section_id") or "") == str(section_id or "")), -1)
    if idx < 0:
        return "", ""
    prev_heading = str(nodes[idx - 1].get("heading") or "").strip() if idx > 0 else ""
    next_heading = str(nodes[idx + 1].get("heading") or "").strip() if idx + 1 < len(nodes) else ""
    return prev_heading, next_heading


def _section_body_text(session: RewriteSession, section_id: str, *, limit: int = 2500) -> str:
    sid = str(section_id or "").strip()
    if not sid:
        return ""
    parts: list[str] = []
    for paragraph in session.ensure_preview().get("paragraphs") or []:
        if str(paragraph.get("section_id") or "") != sid:
            continue
        if paragraph.get("is_heading"):
            continue
        text = str(paragraph.get("text") or "").strip()
        if text:
            parts.append(text)
    return _clip_text("\n".join(parts), limit)


def _section_neighbor_context(session: RewriteSession, nodes: list[dict[str, Any]], section_id: str) -> dict[str, str]:
    idx = next((i for i, node in enumerate(nodes) if str(node.get("section_id") or "") == str(section_id or "")), -1)
    if idx < 0:
        return {
            "previous_heading": "",
            "previous_content": "",
            "next_heading": "",
            "next_content": "",
        }
    prev_node = nodes[idx - 1] if idx > 0 else None
    next_node = nodes[idx + 1] if idx + 1 < len(nodes) else None
    return {
        "previous_heading": str((prev_node or {}).get("heading") or "").strip(),
        "previous_content": _section_body_text(session, str((prev_node or {}).get("section_id") or ""), limit=1800),
        "next_heading": str((next_node or {}).get("heading") or "").strip(),
        "next_content": _section_body_text(session, str((next_node or {}).get("section_id") or ""), limit=1800),
    }


def _soft_llm_config(require_server_llm_config) -> tuple[dict[str, Any] | None, str]:
    """Resolve LLM config without raising HTTPException into silent fallbacks."""
    try:
        config = require_server_llm_config()
    except HTTPException as exc:
        detail = exc.detail
        if isinstance(detail, dict):
            message = str(detail.get("message") or detail)
        else:
            message = str(detail or "LLM is not configured.")
        return None, message
    except Exception as exc:
        return None, str(exc) or "Could not resolve LLM configuration."
    if not isinstance(config, dict) or not config.get("api_key"):
        return None, "LLM is not configured."
    return config, ""


def _clean_section_enhance_output(text: str) -> str:
    from rewrite_engine.sentence_rewriter import _clean_llm_rewrite

    value = _clean_llm_rewrite(text)
    value = re.sub(r"^```(?:[a-zA-Z0-9_-]+)?\s*", "", value.strip())
    value = re.sub(r"\s*```$", "", value)
    return value.strip()


SECTION_AI_SUGGESTION_TYPES = (
    "Merge Content",
    "Split Paragraph",
    "Sentence Simplification",
    "Passive → Active Voice",
    "Grammar Improvement",
    "Verbosity Reduction",
    "Consistency Improvement",
    "Heading Improvement",
    "Convert List to Table",
    "Convert Table to Paragraph",
    "Compliance Improvement",
    "Regulatory Terminology",
    "Missing Information",
    "Duplicate Content",
)


def _clip_text(value: str, limit: int = 1200) -> str:
    text = str(value or "").strip()
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)].rstrip() + "…"


def _heuristic_section_scores(section_text: str) -> dict[str, int]:
    text = str(section_text or "").strip()
    words = re.findall(r"[A-Za-z0-9']+", text)
    sentences = [part.strip() for part in re.split(r"[.!?]+", text) if part.strip()]
    avg_sentence = (len(words) / max(1, len(sentences))) if words else 0
    readability = 88
    if avg_sentence > 28:
        readability -= 18
    elif avg_sentence > 22:
        readability -= 10
    if len(words) > 220:
        readability -= 8
    grammar = 90
    if re.search(r"\b(teh|recieve|seperate|occured)\b", text, flags=re.I):
        grammar -= 20
    if re.search(r"\s{2,}|,{2,}|\.\.", text):
        grammar -= 8
    compliance = 86
    if re.search(r"\b(should try|maybe|approximately|as needed)\b", text, flags=re.I):
        compliance -= 12
    if re.search(r"\bshall\b|\bmust\b", text, flags=re.I):
        compliance = min(95, compliance + 4)
    return {
        "readability_score": max(35, min(98, int(readability))),
        "compliance_score": max(35, min(98, int(compliance))),
        "grammar_score": max(35, min(98, int(grammar))),
    }


def _make_section_suggestion(
    *,
    section_id: str,
    title: str,
    explanation: str,
    before: str,
    after: str,
    confidence: int,
    index: int,
) -> dict[str, Any]:
    suggestion_id = f"ai-{section_id}-{index}-{uuid.uuid4().hex[:8]}"
    return {
        "suggestion_id": suggestion_id,
        "title": str(title or "Suggestion").strip() or "Suggestion",
        "operation": str(title or "Suggestion").strip() or "Suggestion",
        "explanation": str(explanation or "").strip() or "Recommended by AI analysis.",
        "reason": str(explanation or "").strip() or "Recommended by AI analysis.",
        "before": str(before or "").strip(),
        "after": str(after or "").strip(),
        "confidence": max(0, min(100, int(confidence or 70))),
        "status": "pending",
    }


def _normalize_section_suggestions(
    raw_suggestions: list[Any] | None,
    *,
    section_id: str,
    section_text: str,
) -> list[dict[str, Any]]:
    allowed = {item.lower(): item for item in SECTION_AI_SUGGESTION_TYPES}
    aliases = {
        "passive -> active voice": "Passive → Active Voice",
        "passive to active voice": "Passive → Active Voice",
        "split long paragraph": "Split Paragraph",
        "verbosity reduction": "Verbosity Reduction",
        "compliance warning": "Compliance Improvement",
        "readability improvement": "Sentence Simplification",
        "grammar fix": "Grammar Improvement",
        "heading improvement": "Heading Improvement",
    }
    normalized: list[dict[str, Any]] = []
    for idx, item in enumerate(list(raw_suggestions or [])[:14], start=1):
        if not isinstance(item, dict):
            continue
        title_raw = str(
            item.get("title")
            or item.get("operation")
            or item.get("type")
            or item.get("suggestion_type")
            or ""
        ).strip()
        title_key = title_raw.lower()
        title = allowed.get(title_key) or aliases.get(title_key) or title_raw
        if not title:
            continue
        before = str(item.get("before") or item.get("original_text") or item.get("old_text") or "").strip()
        after = str(item.get("after") or item.get("optimized_text") or item.get("new_text") or "").strip()
        if not before:
            before = _clip_text(section_text, 500)
        if not after or after == before:
            continue
        explanation = str(
            item.get("explanation") or item.get("reason") or item.get("rationale") or ""
        ).strip()
        confidence = item.get("confidence", 78)
        try:
            confidence_int = int(float(confidence))
        except (TypeError, ValueError):
            confidence_int = 78
        normalized.append(
            _make_section_suggestion(
                section_id=section_id,
                title=title,
                explanation=explanation,
                before=before,
                after=after,
                confidence=confidence_int,
                index=idx,
            )
        )
    return normalized


def _fallback_section_suggestions(section_id: str, section_text: str, heading: str) -> list[dict[str, Any]]:
    text = str(section_text or "").strip()
    words = [token for token in re.findall(r"[A-Za-z0-9']+", text)]
    recs: list[dict[str, Any]] = []
    idx = 1
    if len(words) > 160:
        midpoint = max(1, len(text) // 2)
        split_at = text.find(". ", midpoint)
        if split_at < 0:
            split_at = midpoint
        else:
            split_at += 1
        before = _clip_text(text, 900)
        after = f"{text[:split_at].strip()}\n\n{text[split_at:].strip()}".strip()
        recs.append(
            _make_section_suggestion(
                section_id=section_id,
                title="Split Paragraph",
                explanation="Long section body can be split for readability.",
                before=before,
                after=after,
                confidence=74,
                index=idx,
            )
        )
        idx += 1
    passive = re.search(
        r"([^.!?\n]*\b(?:is|are|was|were|be|been|being)\s+\w+ed\b[^.!?\n]*[.!?]?)",
        text,
        flags=re.I,
    )
    if passive:
        snippet = passive.group(1).strip()
        active = re.sub(
            r"\b(is|are|was|were|been|being)\s+(\w+ed)\b",
            r"\2",
            snippet,
            count=1,
            flags=re.I,
        )
        active = re.sub(r"\s{2,}", " ", active).strip()
        if active and active.lower() != snippet.lower():
            recs.append(
                _make_section_suggestion(
                    section_id=section_id,
                    title="Passive → Active Voice",
                    explanation="Passive phrasing detected; prefer direct active voice.",
                    before=snippet,
                    after=active,
                    confidence=71,
                    index=idx,
                )
            )
            idx += 1
    if len(words) > 40:
        tightened = re.sub(r"\b(in order to)\b", "to", text, flags=re.I)
        tightened = re.sub(r"\b(due to the fact that)\b", "because", tightened, flags=re.I)
        tightened = re.sub(r"\s{2,}", " ", tightened).strip()
        if tightened != text:
            recs.append(
                _make_section_suggestion(
                    section_id=section_id,
                    title="Verbosity Reduction",
                    explanation="Text can be tightened without changing intent.",
                    before=_clip_text(text, 700),
                    after=_clip_text(tightened, 700),
                    confidence=68,
                    index=idx,
                )
            )
            idx += 1
    if re.search(r"\bshall\b|\bmust\b", text, flags=re.I):
        sample = next(
            (
                part.strip()
                for part in re.split(r"(?<=[.!?])\s+", text)
                if re.search(r"\bshall\b|\bmust\b", part, flags=re.I)
            ),
            _clip_text(text, 240),
        )
        recs.append(
            _make_section_suggestion(
                section_id=section_id,
                title="Compliance Improvement",
                explanation="Strengthen obligation clarity while preserving regulatory intent.",
                before=sample,
                after=sample.replace("should", "shall").replace("Should", "Shall"),
                confidence=66,
                index=idx,
            )
        )
        idx += 1
    heading_text = str(heading or "").strip()
    if heading_text and heading_text.lower() in {"untitled section", "section", "new section"}:
        improved = "Procedure Overview" if not text else (text.split(".")[0][:72].strip() or "Section Title")
        recs.append(
            _make_section_suggestion(
                section_id=section_id,
                title="Heading Improvement",
                explanation="Heading is generic; use a specific section title.",
                before=heading_text,
                after=improved,
                confidence=70,
                index=idx,
            )
        )
    return recs[:8]


def _fallback_section_recommendations(section_text: str) -> list[dict[str, Any]]:
    """Legacy helper kept for callers that only need operation/reason pairs."""
    suggestions = _fallback_section_suggestions("section", section_text, "")
    return [{"operation": item["title"], "reason": item["explanation"]} for item in suggestions]


def _detected_issues_from_suggestions(suggestions: list[dict[str, Any]]) -> list[str]:
    issues: list[str] = []
    for item in suggestions:
        title = str(item.get("title") or item.get("operation") or "").strip()
        if title and title not in issues:
            issues.append(title)
    return issues


def _parse_llm_json_object(raw_text: str) -> dict[str, Any]:
    cleaned = str(raw_text or "").strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`")
        cleaned = cleaned.replace("json", "", 1).strip()
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start >= 0 and end > start:
        cleaned = cleaned[start : end + 1]
    parsed = json.loads(cleaned)
    if not isinstance(parsed, dict):
        raise ValueError("LLM response was not a JSON object.")
    return parsed


def _apply_text_replacement(haystack: str, before: str, after: str) -> tuple[str, bool]:
    source = str(haystack or "")
    needle = str(before or "")
    replacement = str(after or "")
    if not needle:
        return source, False
    if needle in source:
        return source.replace(needle, replacement, 1), True
    # Soft match on collapsed whitespace.
    soft_source = re.sub(r"\s+", " ", source)
    soft_needle = re.sub(r"\s+", " ", needle)
    idx = soft_source.find(soft_needle)
    if idx < 0:
        return source, False
    # Fall back to whole-string replacement when soft match succeeds on full body.
    if soft_needle == soft_source.strip():
        return replacement, True
    return source.replace(needle.strip(), replacement, 1) if needle.strip() in source else (source, False)


def _apply_ai_suggestion_to_working_document(
    session: RewriteSession,
    *,
    section_id: str,
    suggestion: dict[str, Any],
) -> bool:
    """Apply one AI suggestion into preview_document only (no PDF/DOCX regeneration)."""
    before = str(suggestion.get("before") or "").strip()
    after = str(suggestion.get("after") or "").strip()
    title = str(suggestion.get("title") or suggestion.get("operation") or "").strip().lower()
    if not after:
        return False

    nodes = list(((session.meta or {}).get("outline_nodes")) or [])
    node = next((item for item in nodes if str(item.get("section_id") or "") == section_id), None)
    paragraphs = list((session.ensure_preview().get("paragraphs") or []))
    changed = False

    if "heading" in title and node is not None:
        new_heading = _sanitize_outline_heading(after) or after
        old_heading = str(node.get("heading") or "").strip()
        if new_heading and new_heading != old_heading:
            node["heading"] = new_heading
            heading_pid = str(node.get("paragraph_id") or "")
            for paragraph in paragraphs:
                if str(paragraph.get("paragraph_id") or "") == heading_pid:
                    number = str(node.get("number") or "").strip()
                    paragraph["text"] = f"{number} {new_heading}".strip()
                    changed = True
                    break
            if changed:
                session.meta = dict(session.meta or {})
                session.meta["outline_nodes"] = nodes
                session.preview_document = {"paragraphs": paragraphs}
                return True

    if not before:
        return False

    # Prefer exact paragraph match.
    for paragraph in paragraphs:
        if str(paragraph.get("section_id") or "") != section_id:
            continue
        if paragraph.get("is_heading"):
            continue
        text = str(paragraph.get("text") or "")
        updated, ok = _apply_text_replacement(text, before, after)
        if ok:
            paragraph["text"] = updated
            changed = True
            break

    if not changed:
        # Multi-paragraph / whole-section replacement.
        body_idxs = [
            idx
            for idx, paragraph in enumerate(paragraphs)
            if str(paragraph.get("section_id") or "") == section_id and not paragraph.get("is_heading")
        ]
        joined = "\n".join(str(paragraphs[idx].get("text") or "") for idx in body_idxs)
        updated, ok = _apply_text_replacement(joined, before, after)
        if ok and body_idxs:
            parts = [part.strip() for part in re.split(r"\n\s*\n", updated) if part.strip()] or [updated]
            # Replace first body paragraph and clear extras when collapsing.
            paragraphs[body_idxs[0]]["text"] = parts[0]
            for extra_idx, part in zip(body_idxs[1:], parts[1:]):
                paragraphs[extra_idx]["text"] = part
            for leftover in body_idxs[len(parts) :]:
                paragraphs[leftover]["text"] = ""
            changed = True

    if changed:
        session.preview_document = {"paragraphs": paragraphs}
    return changed


def _snapshot_outline_state(session: RewriteSession) -> dict[str, Any]:
    return {
        "outline_nodes": copy.deepcopy((session.meta or {}).get("outline_nodes") or []),
        "preview_document": copy.deepcopy(session.ensure_preview()),
        "section_map": copy.deepcopy(session.section_map or []),
        "selected_section_ids": list(session.selected_section_ids or []),
        "selected_section_id": str((session.meta or {}).get("selected_section_id") or session.selected_section_id or ""),
    }


def _push_outline_undo(session: RewriteSession) -> None:
    session.meta = dict(session.meta or {})
    stack = list(session.meta.get("outline_undo_stack") or [])
    stack.append(_snapshot_outline_state(session))
    # Keep memory bounded.
    session.meta["outline_undo_stack"] = stack[-20:]


def _pop_outline_undo(session: RewriteSession) -> bool:
    session.meta = dict(session.meta or {})
    stack = list(session.meta.get("outline_undo_stack") or [])
    if not stack:
        return False
    snap = stack.pop()
    session.meta["outline_undo_stack"] = stack
    session.meta["outline_nodes"] = copy.deepcopy(snap.get("outline_nodes") or [])
    session.preview_document = copy.deepcopy(snap.get("preview_document") or {})
    session.section_map = copy.deepcopy(snap.get("section_map") or [])
    session.selected_section_ids = list(snap.get("selected_section_ids") or [])
    selected_section_id = str(snap.get("selected_section_id") or "").strip()
    session.meta["selected_section_id"] = selected_section_id
    session.selected_section_id = selected_section_id or None
    return True


def _build_outline_nodes_from_section_map(session: RewriteSession) -> list[dict[str, Any]]:
    """Build outline nodes from hierarchical section_map (preserves Title Page + nesting)."""
    sections = list(session.section_map or [])
    nodes: list[dict[str, Any]] = []
    for section in sections:
        section_id = str(section.get("section_id") or "").strip()
        heading = re.sub(r"\s+", " ", str(section.get("heading") or "")).strip()
        if not section_id or not heading:
            continue
        heading_key = heading.lower()
        if heading_key in {"header", "footer"}:
            continue
        if section_id.lower() in {"header-section", "footer-section"}:
            continue
        if section_id.lower().startswith(("header-", "footer-")):
            continue
        paragraphs = list(section.get("paragraphs") or [])
        paragraph_id = ""
        for paragraph in paragraphs:
            pid = str(paragraph.get("paragraph_id") or "").strip()
            if not pid:
                continue
            if paragraph.get("is_heading") or not paragraph_id:
                paragraph_id = pid
            if paragraph.get("is_heading"):
                break
        if not paragraph_id and section.get("paragraph_ids"):
            paragraph_id = str((section.get("paragraph_ids") or [""])[0] or "").strip()
        level = max(1, int(section.get("heading_level") or 1))
        parent_id = str(section.get("parent_id") or "").strip() or None
        heading_norm = re.sub(r"\s+", " ", heading).strip().lower().rstrip(":")
        parent_heading = ""
        if parent_id:
            parent = next(
                (
                    item
                    for item in sections
                    if str(item.get("section_id") or "") == parent_id
                ),
                None,
            )
            parent_heading = re.sub(
                r"\s+", " ", str((parent or {}).get("heading") or "")
            ).strip().lower().rstrip(":")
        # Canonical chapter titles stay top-level, except structured-abstract /
        # Declarations children which must remain nested for expand/collapse.
        from rewrite_engine.section_mapper import (
            _ABSTRACT_NESTED_TITLES,
            _ABSTRACT_PARENT_TITLES,
            _DECLARATIONS_NESTED_TITLES,
            _DECLARATIONS_PARENT_TITLES,
            _normalize_heading_key,
        )

        heading_key = _normalize_heading_key(heading)
        parent_key = _normalize_heading_key(parent_heading)
        nest_under_abstract = parent_key in _ABSTRACT_PARENT_TITLES and heading_key in _ABSTRACT_NESTED_TITLES
        nest_under_declarations = (
            parent_key in _DECLARATIONS_PARENT_TITLES and heading_key in _DECLARATIONS_NESTED_TITLES
        )
        if heading_key in _CANONICAL_CHAPTER_TITLES and not nest_under_abstract and not nest_under_declarations:
            if not parent_id or parent_key == "title page":
                level = 1
                parent_id = None
            elif level <= 1 and parent_key not in _ABSTRACT_PARENT_TITLES | _DECLARATIONS_PARENT_TITLES:
                level = 1
                parent_id = None
        if nest_under_abstract or nest_under_declarations:
            level = max(2, level if level > 1 else 2)
        node = {
            "id": section_id,
            "section_id": section_id,
            "parent_id": parent_id,
            "level": level,
            "number": str(section.get("section_number") or "").strip(),
            "heading": heading,
            "source_text": heading,
            "paragraph_id": paragraph_id,
        }
        if section.get("template_only") or str(section.get("source") or "") == "template":
            node["template_only"] = True
            node["source"] = "template"
            node["badge"] = "Template"
        # Never nest body chapters under Title Page.
        if parent_id and parent_key == "title page":
            parent_id = None
            level = 1
            node["parent_id"] = None
            node["level"] = 1
        nodes.append(node)
    return nodes


def _build_outline_nodes_from_preview(session: RewriteSession) -> list[dict[str, Any]]:
    paragraphs = _outline_source_paragraphs(session)
    nodes: list[dict[str, Any]] = []
    stack: list[tuple[int, str]] = []
    existing_nodes = list(((session.meta or {}).get("outline_nodes")) or [])
    existing_section_by_paragraph: dict[str, str] = {}
    for item in existing_nodes:
        paragraph_id = str(item.get("paragraph_id") or "").strip()
        section_id = str(item.get("section_id") or item.get("id") or "").strip()
        if paragraph_id and section_id:
            existing_section_by_paragraph[paragraph_id] = section_id
    used_section_ids: set[str] = set()

    def stable_section_id(seed: str) -> str:
        digest = hashlib.sha1(seed.encode("utf-8")).hexdigest()[:8]
        return f"sec_{digest}"

    def reserve_section_id(candidate: str, seed: str) -> str:
        text = str(candidate or "").strip()
        if not text:
            text = stable_section_id(seed)
        while text in used_section_ids:
            text = f"sec_{uuid.uuid4().hex[:8]}"
        used_section_ids.add(text)
        return text

    number_only_re = re.compile(r"^\s*(\d+(?:\.\d+)*)(?:\.|\))?\s*$")
    consumed_title_ids: set[str] = set()
    first_heading_index: int | None = None
    for index, paragraph in enumerate(paragraphs):
        paragraph_id = str(paragraph.get("paragraph_id") or "").strip()
        if not paragraph_id or paragraph_id in consumed_title_ids:
            continue
        text = re.sub(r"\s+", " ", str(paragraph.get("text") or "")).strip()
        trailing_heading = None
        anchor_paragraph = paragraph
        anchor_paragraph_id = paragraph_id
        if text and number_only_re.match(text):
            split = _find_split_outline_heading(paragraphs, index)
            if split:
                trailing_heading, title_para = split
                title_id = str(title_para.get("paragraph_id") or "").strip()
                if title_id:
                    # Anchor on the title so SCOPE body (and PDF column leftovers)
                    # before RESPONSIBILITY stay with the previous top-level section.
                    anchor_paragraph = title_para
                    anchor_paragraph_id = title_id
                    consumed_title_ids.add(title_id)
                # Parse against the numbered paragraph so number + title merge correctly.
                parsed = _outline_display_fields(paragraph, trailing_heading=trailing_heading)
            else:
                parsed = _outline_display_fields(paragraph, trailing_heading=None)
        else:
            parsed = _outline_display_fields(paragraph, trailing_heading=None)
        if not parsed:
            continue
        if first_heading_index is None:
            first_heading_index = index
        number, heading, source_text = parsed
        style_name = str(anchor_paragraph.get("style_name") or paragraph.get("style_name") or "")
        style_level = _heading_level_from_style(style_name)
        paragraph_level = 0
        for candidate in (anchor_paragraph, paragraph):
            try:
                paragraph_level = int(candidate.get("heading_level") or 0)
            except (TypeError, ValueError):
                paragraph_level = 0
            if paragraph_level > 0:
                break
            outline = candidate.get("outline_level")
            if outline is not None:
                try:
                    paragraph_level = max(1, min(6, int(outline) + 1))
                except (TypeError, ValueError):
                    paragraph_level = 0
            if paragraph_level > 0:
                break
        if number:
            level = _outline_level_from_number(number)
        elif style_level > 0:
            level = style_level
        elif paragraph_level > 0:
            level = paragraph_level
        else:
            level = 1
        while stack and stack[-1][0] >= level:
            stack.pop()
        parent_id = stack[-1][1] if stack else None
        section_id = reserve_section_id(
            existing_section_by_paragraph.get(anchor_paragraph_id)
            or existing_section_by_paragraph.get(paragraph_id)
            or str(anchor_paragraph.get("section_id") or paragraph.get("section_id") or ""),
            anchor_paragraph_id or paragraph_id,
        )
        node = {
            "id": section_id,
            "section_id": section_id,
            "parent_id": parent_id,
            "level": int(level),
            "number": number,
            "heading": heading,
            "source_text": source_text,
            "paragraph_id": anchor_paragraph_id,
        }
        nodes.append(node)
        stack.append((int(level), section_id))

    # Keep first-page title/author content as a Title Page section.
    if paragraphs and (first_heading_index or 0) > 0:
        title_seed = str(paragraphs[0].get("paragraph_id") or "title-page")
        title_section_id = reserve_section_id(
            existing_section_by_paragraph.get(title_seed) or "section-title-page",
            title_seed,
        )
        title_node = {
            "id": title_section_id,
            "section_id": title_section_id,
            "parent_id": None,
            "level": 1,
            "number": "",
            "heading": "Title Page",
            "source_text": "Title Page",
            "paragraph_id": str(paragraphs[0].get("paragraph_id") or ""),
        }
        nodes = [title_node] + nodes

    if not nodes:
        first_id = "p-outline-1"
        first_section_id = "sec_00000001"
        paragraph = {
            "paragraph_id": first_id,
            "paragraph_number": 1,
            "text": "1 New Section",
            "style_name": "Heading 1",
            "is_heading": True,
            "section_id": first_section_id,
            "block_type": "text",
            "page_number": 1,
        }
        session.preview_document = {"paragraphs": [paragraph]}
        nodes = [
            {
                "id": first_section_id,
                "section_id": first_section_id,
                "parent_id": None,
                "level": 1,
                "number": "1",
                "heading": "New Section",
                "source_text": "1 New Section",
                "paragraph_id": first_id,
            }
        ]
    return nodes


def _renumber_outline_nodes(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    index = {str(node.get("section_id") or node.get("id")): node for node in nodes}
    children: dict[str | None, list[dict[str, Any]]] = {}
    for node in nodes:
        parent = str(node.get("parent_id") or "") or None
        children.setdefault(parent, []).append(node)

    def visit(parent_id: str | None, prefix: str) -> None:
        siblings = children.get(parent_id) or []
        for pos, node in enumerate(siblings, start=1):
            number = f"{prefix}.{pos}" if prefix else str(pos)
            node["number"] = number
            node["level"] = _outline_level_from_number(number)
            visit(str(node.get("section_id") or node.get("id")), number)

    visit(None, "")
    # Preserve original order; only numbers/levels are updated.
    return [index[str(node.get("section_id") or node.get("id"))] for node in nodes]


def _sync_outline_headings_to_preview(session: RewriteSession, nodes: list[dict[str, Any]]) -> None:
    paragraphs = list((session.ensure_preview().get("paragraphs") or []))
    by_id = {str(item.get("paragraph_id") or ""): item for item in paragraphs}
    for node in nodes:
        paragraph_id = str(node.get("paragraph_id") or "")
        if not paragraph_id:
            continue
        paragraph = by_id.get(paragraph_id)
        if not paragraph:
            continue
        heading = str(node.get("heading") or "").strip() or "Untitled Section"
        number = str(node.get("number") or "").strip()
        paragraph["text"] = f"{number} {heading}".strip()
        paragraph["is_heading"] = True
        paragraph["style_name"] = f"Heading {min(6, max(1, int(node.get('level', 1) or 1)))}"
    session.preview_document = {"paragraphs": paragraphs}


def _rebuild_section_map_from_outline(session: RewriteSession, nodes: list[dict[str, Any]]) -> None:
    paragraphs = list((session.ensure_preview().get("paragraphs") or []))
    para_index = {str(item.get("paragraph_id") or ""): idx for idx, item in enumerate(paragraphs)}
    ordered_nodes = [node for node in nodes if str(node.get("paragraph_id") or "") in para_index]
    ordered_nodes.sort(key=lambda node: para_index.get(str(node.get("paragraph_id") or ""), 10**9))
    sections: list[dict[str, Any]] = []
    selected_ids: list[str] = []
    for idx, node in enumerate(ordered_nodes):
        section_id = str(node.get("section_id") or node.get("id"))
        start_para = str(node.get("paragraph_id") or "")
        start_idx = para_index.get(start_para, 0)
        node_level = int(node.get("level", 1) or 1)
        end_idx = len(paragraphs) - 1
        for after in ordered_nodes[idx + 1 :]:
            after_level = int(after.get("level", 1) or 1)
            after_idx = para_index.get(str(after.get("paragraph_id") or ""), len(paragraphs))
            if after_level <= node_level:
                end_idx = max(start_idx, after_idx - 1)
                break
        block_paras = paragraphs[start_idx : end_idx + 1]
        for paragraph in block_paras:
            paragraph["section_id"] = section_id
        section = {
            "section_id": section_id,
            "section_number": str(node.get("number") or ""),
            "heading": str(node.get("heading") or "Untitled Section"),
            "parent_id": str(node.get("parent_id") or "").strip() or None,
            "heading_level": int(node.get("level") or 1),
            "source": str(node.get("source") or "manuscript"),
            "template_only": bool(node.get("template_only")),
            "start_paragraph": start_para,
            "end_paragraph": str(block_paras[-1].get("paragraph_id") or start_para) if block_paras else start_para,
            "original_text": "\n".join(str(item.get("text") or "") for item in block_paras),
            "paragraph_ids": [str(item.get("paragraph_id") or "") for item in block_paras if str(item.get("paragraph_id") or "")],
            "paragraphs": copy.deepcopy(block_paras),
            "subsections": [],
        }
        sections.append(section)
        selected_ids.append(section_id)
    session.section_map = sections
    session.selected_section_ids = selected_ids


def _paragraph_number_from_id(paragraph_id: str) -> int:
    raw = str(paragraph_id or "").strip()
    match = re.match(r"^p-(\d+)$", raw, flags=re.IGNORECASE)
    if not match:
        return 0
    try:
        return int(match.group(1))
    except Exception:
        return 0


def _normalize_table_match_text(value: Any) -> str:
    text = str(value or "")
    text = text.replace("\u00a0", " ")
    text = re.sub(r"\s+", " ", text).strip().lower()
    return text


_OUTLINE_OR_LIST_TOKEN_RE = re.compile(
    r"^(?:"
    r"\d+(?:\.\d+){0,4}\.?|"  # 6.1.1 / 2.0
    r"[a-z]\.|"  # a.
    r"\([a-z]\)|"  # (a)
    r"[ivxlcdm]+\.|"  # iii.
    r"\([ivxlcdm]+\)|"  # (iii)
    r"[-•*]"
    r")$",
    re.IGNORECASE,
)


def _looks_like_outline_or_list_token(value: Any) -> bool:
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    if not text or len(text) > 24:
        return False
    return bool(_OUTLINE_OR_LIST_TOKEN_RE.match(text))


def _looks_like_list_or_outline_paragraph(value: Any) -> bool:
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    if not text:
        return False
    if _looks_like_outline_or_list_token(text):
        return True
    return bool(
        re.match(
            r"^(?:\d+(?:\.\d+){0,4}\.?|[a-z]\.|\([a-z]\)|[ivxlcdm]+\.|\([ivxlcdm]+\))\s+\S+",
            text,
            flags=re.IGNORECASE,
        )
    )


def _pdf_table_grid_shape(rows: list[list[str]]) -> tuple[int, int]:
    row_count = len(rows)
    col_count = max((len(row) for row in rows), default=0)
    return row_count, col_count


def _pdf_table_grid_quality(rows: list[list[str]]) -> tuple[bool, str]:
    """Accept only grids that look like genuine tables (not lists/alignment artifacts)."""
    if not rows:
        return False, "empty_grid"
    row_count, col_count = _pdf_table_grid_shape(rows)
    if row_count < 2:
        return False, "fewer_than_two_rows"
    if col_count < 2:
        return False, "single_column_not_a_table"

    non_empty_cells: list[str] = []
    nonempty_cols = 0
    for col_idx in range(col_count):
        col_values = [str((row[col_idx] if col_idx < len(row) else "") or "").strip() for row in rows]
        if any(col_values):
            nonempty_cols += 1
        for value in col_values:
            if value:
                non_empty_cells.append(value)
    if nonempty_cols < 2:
        return False, "fewer_than_two_nonempty_columns"
    if len(non_empty_cells) < 4:
        return False, "too_few_populated_cells"

    outline_hits = sum(1 for value in non_empty_cells if _looks_like_outline_or_list_token(value))
    list_hits = sum(1 for value in non_empty_cells if _looks_like_list_or_outline_paragraph(value))
    if outline_hits and outline_hits / max(1, len(non_empty_cells)) >= 0.55:
        return False, "mostly_outline_or_list_tokens"
    if list_hits and list_hits / max(1, len(non_empty_cells)) >= 0.7 and nonempty_cols <= 2:
        # Two-column PDF flow of numbered procedure lines, not a real table.
        return False, "mostly_numbered_list_alignment"

    # Require at least one header-like short multi-cell first row.
    first_row = [str(cell or "").strip() for cell in (rows[0] or [])]
    first_nonempty = [cell for cell in first_row if cell]
    if len(first_nonempty) < 2:
        return False, "missing_multi_cell_header_row"
    return True, "genuine_multi_cell_table"


def _extract_pdf_table_grids(source_path: Path) -> list[list[list[str]]]:
    try:
        import pdfplumber
    except Exception:
        return []
    grids: list[list[list[str]]] = []
    try:
        with pdfplumber.open(str(source_path)) as pdf:
            for page_number, page in enumerate(pdf.pages, start=1):
                # Prefer line/lattice tables; text-aligned extraction invents tables from lists.
                settings_chain = (
                    {
                        "vertical_strategy": "lines",
                        "horizontal_strategy": "lines",
                        "intersection_tolerance": 5,
                    },
                    {
                        "vertical_strategy": "lines_strict",
                        "horizontal_strategy": "lines_strict",
                    },
                )
                page_tables: list[list[list[str]]] = []
                for settings in settings_chain:
                    try:
                        found = page.extract_tables(table_settings=settings) or []
                    except Exception:
                        found = []
                    if found:
                        page_tables = found
                        break
                if not page_tables:
                    # Last resort text strategy, but still quality-filter below.
                    try:
                        page_tables = page.extract_tables() or []
                    except Exception:
                        page_tables = []

                for table_pos, raw_table in enumerate(page_tables):
                    rows: list[list[str]] = []
                    for raw_row in raw_table or []:
                        row = [str(cell or "") for cell in (raw_row or [])]
                        if any(cell.strip() for cell in row):
                            rows.append(row)
                    accepted, reason = _pdf_table_grid_quality(rows)
                    sample = " | ".join(
                        re.sub(r"\s+", " ", str(cell or "")).strip()[:40]
                        for cell in ((rows[0] if rows else [])[:4])
                    )
                    logger.info(
                        "table_classify source=pdf_page source_element=pdfplumber_table "
                        "page=%s table_pos=%s detected=%s reason=%s rows=%s cols=%s sample=%r",
                        page_number,
                        table_pos,
                        "table" if accepted else "rejected",
                        reason,
                        len(rows),
                        max((len(row) for row in rows), default=0),
                        sample,
                    )
                    if accepted:
                        grids.append(rows)
    except Exception:
        logger.exception("Could not extract PDF tables for geometry enrichment from %s", source_path)
        return []
    return grids


def _strip_weak_table_annotations(paragraphs: list[dict[str, Any]]) -> int:
    """Drop in_table flags when a table_index collapses to list-like / single-column content."""
    by_table: dict[int, list[dict[str, Any]]] = {}
    for paragraph in paragraphs:
        if not bool(paragraph.get("in_table")):
            continue
        table_index = int(paragraph.get("table_index", -1) if paragraph.get("table_index") is not None else -1)
        if table_index < 0:
            continue
        by_table.setdefault(table_index, []).append(paragraph)

    cleared = 0
    for table_index, members in by_table.items():
        cols = {
            int(item.get("cell_index", -1) if item.get("cell_index") is not None else -1)
            for item in members
            if int(item.get("cell_index", -1) if item.get("cell_index") is not None else -1) >= 0
        }
        texts = [str(item.get("text") or "").strip() for item in members if str(item.get("text") or "").strip()]
        outline_only = sum(1 for text in texts if _looks_like_outline_or_list_token(text))
        list_hits = sum(1 for text in texts if _looks_like_list_or_outline_paragraph(text))
        list_ratio = list_hits / max(1, len(texts)) if texts else 0.0
        outline_ratio = outline_only / max(1, len(texts)) if texts else 0.0

        # Body cells that are only outline tokens (e.g. "6.1.4.") indicate a broken
        # PDF table match where list numbering was pulled into a fake grid.
        body_members = [
            item
            for item in members
            if int(item.get("row_index", -1) if item.get("row_index") is not None else -1) > 0
        ]
        body_texts = [str(item.get("text") or "").strip() for item in body_members if str(item.get("text") or "").strip()]
        body_outline_ratio = (
            sum(1 for text in body_texts if _looks_like_outline_or_list_token(text)) / max(1, len(body_texts))
            if body_texts
            else 0.0
        )

        keep = True
        reason = "keep_multi_column_table"
        if len(cols) < 2:
            keep = False
            reason = "strip_single_column_or_sparse"
        elif len(texts) < 4:
            keep = False
            reason = "strip_too_few_cells"
        elif outline_ratio >= 0.35 and len(cols) <= 2:
            keep = False
            reason = "strip_outline_token_heavy"
        elif body_outline_ratio >= 0.5 and len(cols) <= 3:
            keep = False
            reason = "strip_body_mostly_numbering_tokens"
        elif list_ratio >= 0.7 and len(cols) <= 2:
            keep = False
            reason = "strip_list_dominated_table"

        logger.info(
            "table_classify source=paragraph_annotations source_element=table_index_%s "
            "detected=%s reason=%s cells=%s cols=%s list_ratio=%.2f outline_ratio=%.2f body_outline_ratio=%.2f",
            table_index,
            "table" if keep else "paragraphs",
            reason,
            len(members),
            len(cols),
            list_ratio,
            outline_ratio,
            body_outline_ratio,
        )
        if keep:
            continue
        for item in members:
            item["in_table"] = False
            item["table_index"] = -1
            item["row_index"] = -1
            item["cell_index"] = -1
            cleared += 1
            logger.info(
                "table_classify source=paragraph source_element=%s detected=paragraph "
                "reason=cleared_false_table_annotation text=%r",
                item.get("paragraph_id"),
                str(item.get("text") or "")[:80],
            )
    return cleared


def _match_pdf_table_geometry_onto_paragraphs(
    paragraphs: list[dict[str, Any]],
    tables: list[list[list[str]]],
) -> bool:
    """Annotate flat PDF paragraph streams with table/row/cell coordinates."""
    if not paragraphs or not tables:
        return False
    changed = False
    cursor = 0
    total = len(paragraphs)

    def para_text(index: int) -> str:
        return _normalize_table_match_text((paragraphs[index] or {}).get("text"))

    for table_index, rows in enumerate(tables):
        flat_cells: list[tuple[int, int, list[str], str]] = []
        for row_index, row in enumerate(rows):
            for cell_index, cell in enumerate(row):
                lines = [line.strip() for line in str(cell or "").splitlines() if line.strip()]
                joined = _normalize_table_match_text(" ".join(lines))
                if not lines and not joined:
                    continue
                flat_cells.append((row_index, cell_index, lines, joined))
        if not flat_cells:
            logger.info(
                "table_classify source=pdf_match source_element=table_%s detected=skipped reason=no_nonempty_cells",
                table_index,
            )
            continue

        start = None
        first_lines, first_joined = flat_cells[0][2], flat_cells[0][3]
        first_token = _normalize_table_match_text(first_lines[0]) if first_lines else first_joined
        for index in range(cursor, total):
            current = para_text(index)
            if not current:
                continue
            if current == first_token or current == first_joined:
                start = index
                break
        if start is None:
            logger.info(
                "table_classify source=pdf_match source_element=table_%s detected=skipped "
                "reason=header_anchor_not_found sample=%r",
                table_index,
                first_token[:80],
            )
            continue

        index = start
        matched = 0
        for row_index, cell_index, lines, joined in flat_cells:
            if index >= total:
                break
            # Prefer matching whole cell as one paragraph (common PDF flatten mode).
            if joined and para_text(index) == joined:
                paragraphs[index]["in_table"] = True
                paragraphs[index]["table_index"] = table_index
                paragraphs[index]["row_index"] = row_index
                paragraphs[index]["cell_index"] = cell_index
                logger.info(
                    "table_classify source=paragraph source_element=%s detected=table "
                    "reason=matched_pdf_table_cell table=%s row=%s cell=%s text=%r",
                    paragraphs[index].get("paragraph_id"),
                    table_index,
                    row_index,
                    cell_index,
                    str(paragraphs[index].get("text") or "")[:80],
                )
                changed = True
                matched += 1
                index += 1
                continue
            # Otherwise match each non-empty cell line to consecutive paragraphs.
            line_tokens = [_normalize_table_match_text(line) for line in lines if _normalize_table_match_text(line)]
            if not line_tokens:
                continue

            def try_match_at(pos: int) -> bool:
                if joined and para_text(pos) == joined:
                    return True
                if pos + len(line_tokens) > total:
                    return False
                return all(para_text(pos + offset) == token for offset, token in enumerate(line_tokens))

            match_pos = index if try_match_at(index) else None
            if match_pos is None:
                for probe in range(index, min(total, index + 6)):
                    if try_match_at(probe):
                        match_pos = probe
                        break
            if match_pos is None:
                # Cell omitted from the flattened paragraph stream (common for blank/header cells).
                continue

            index = match_pos
            if joined and para_text(index) == joined:
                paragraphs[index]["in_table"] = True
                paragraphs[index]["table_index"] = table_index
                paragraphs[index]["row_index"] = row_index
                paragraphs[index]["cell_index"] = cell_index
                logger.info(
                    "table_classify source=paragraph source_element=%s detected=table "
                    "reason=matched_pdf_table_cell table=%s row=%s cell=%s text=%r",
                    paragraphs[index].get("paragraph_id"),
                    table_index,
                    row_index,
                    cell_index,
                    str(paragraphs[index].get("text") or "")[:80],
                )
                changed = True
                matched += 1
                index += 1
                continue
            for offset, _token in enumerate(line_tokens):
                target = index + offset
                paragraphs[target]["in_table"] = True
                paragraphs[target]["table_index"] = table_index
                paragraphs[target]["row_index"] = row_index
                paragraphs[target]["cell_index"] = cell_index
                logger.info(
                    "table_classify source=paragraph source_element=%s detected=table "
                    "reason=matched_pdf_table_line table=%s row=%s cell=%s text=%r",
                    paragraphs[target].get("paragraph_id"),
                    table_index,
                    row_index,
                    cell_index,
                    str(paragraphs[target].get("text") or "")[:80],
                )
                changed = True
                matched += 1
            index += len(line_tokens)
        cursor = max(cursor, index)
        logger.info(
            "table_classify source=pdf_match source_element=table_%s detected=table "
            "reason=matched_cells count=%s",
            table_index,
            matched,
        )

    cleared = _strip_weak_table_annotations(paragraphs)
    if cleared:
        changed = True
    return changed


def _enrich_preview_document_table_geometry(
    session: RewriteSession,
    *,
    source_path: Path | None,
) -> bool:
    """Attach table row/cell coordinates onto preview paragraphs (idempotent)."""
    session.meta = dict(session.meta or {})
    # Bump key when enrichment logic changes so existing sessions re-annotate once.
    enrich_key = "table_geometry_enriched_v6"
    if bool(session.meta.get(enrich_key)):
        return False
    paragraphs = list((session.ensure_preview().get("paragraphs") or []))
    if not paragraphs:
        session.meta[enrich_key] = True
        return True
    if source_path is None or not Path(source_path).is_file():
        session.meta[enrich_key] = True
        return True

    # Clear prior inferred PDF table flags before re-classification.
    for paragraph in paragraphs:
        if bool(paragraph.get("in_table")) or int(paragraph.get("table_index", -1) or -1) >= 0:
            # Keep DOCX OOXML table flags when we re-read from DOCX below.
            if Path(source_path).suffix.lower() == ".pdf":
                paragraph["in_table"] = False
                paragraph["table_index"] = -1
                paragraph["row_index"] = -1
                paragraph["cell_index"] = -1

    changed = False
    suffix = Path(source_path).suffix.lower()
    if suffix == ".docx":
        try:
            entries = read_document(source_path, align_pages=False)
        except Exception:
            logger.exception("Could not read DOCX for table geometry enrichment")
            session.meta[enrich_key] = True
            return True
        by_number: dict[int, dict[str, Any]] = {}
        for entry in entries:
            number = int(entry.get("paragraph_number", 0) or 0)
            if number:
                by_number[number] = entry
        for paragraph in paragraphs:
            number = int(paragraph.get("paragraph_number", 0) or 0) or _paragraph_number_from_id(
                str(paragraph.get("paragraph_id") or "")
            )
            entry = by_number.get(number)
            if not entry:
                continue
            # After rewrite, paragraph numbers are remapped — only apply when text matches.
            if _normalize_table_match_text(entry.get("text")) != _normalize_table_match_text(
                paragraph.get("text")
            ):
                continue
            in_table = bool(entry.get("in_table"))
            table_index = int(entry.get("table_index", -1) if entry.get("table_index") is not None else -1)
            row_index = int(entry.get("row_index", -1) if entry.get("row_index") is not None else -1)
            cell_index = int(entry.get("cell_index", -1) if entry.get("cell_index") is not None else -1)
            logger.info(
                "table_classify source=docx_ooxml source_element=%s detected=%s "
                "reason=%s table=%s row=%s cell=%s text=%r",
                paragraph.get("paragraph_id"),
                "table" if in_table else "paragraph",
                "w:tbl_structure" if in_table else "body_paragraph",
                table_index,
                row_index,
                cell_index,
                str(paragraph.get("text") or "")[:80],
            )
            if (
                bool(paragraph.get("in_table")) == in_table
                and int(paragraph.get("table_index", -1) if paragraph.get("table_index") is not None else -1) == table_index
                and int(paragraph.get("row_index", -1) if paragraph.get("row_index") is not None else -1) == row_index
                and int(paragraph.get("cell_index", -1) if paragraph.get("cell_index") is not None else -1) == cell_index
            ):
                continue
            paragraph["in_table"] = in_table
            paragraph["table_index"] = table_index
            paragraph["row_index"] = row_index
            paragraph["cell_index"] = cell_index
            changed = True
    elif suffix == ".pdf":
        tables = _extract_pdf_table_grids(Path(source_path))
        changed = _match_pdf_table_geometry_onto_paragraphs(paragraphs, tables)

    if changed:
        session.preview_document = {"paragraphs": paragraphs}
        if session.original_document and isinstance(session.original_document, dict):
            original_paras = list((session.original_document.get("paragraphs") or []))
            original_by_id = {
                str(item.get("paragraph_id") or ""): item for item in original_paras if str(item.get("paragraph_id") or "")
            }
            for paragraph in paragraphs:
                original = original_by_id.get(str(paragraph.get("paragraph_id") or ""))
                if not original:
                    continue
                original["in_table"] = bool(paragraph.get("in_table"))
                original["table_index"] = int(paragraph.get("table_index", -1) if paragraph.get("table_index") is not None else -1)
                original["row_index"] = int(paragraph.get("row_index", -1) if paragraph.get("row_index") is not None else -1)
                original["cell_index"] = int(paragraph.get("cell_index", -1) if paragraph.get("cell_index") is not None else -1)
            session.original_document = {"paragraphs": original_paras}
        # Keep section editor source in sync — it prefers section_map over preview_document.
        _sync_table_geometry_into_section_map(session, paragraphs)
    else:
        # Even when preview already had geometry, mirror it into section_map for the editor.
        _sync_table_geometry_into_section_map(session, paragraphs)
    session.meta[enrich_key] = True
    # Force older enrichment keys off so stale classification is not trusted.
    session.meta.pop("table_geometry_enriched_v5", None)
    session.meta.pop("table_geometry_enriched_v4", None)
    session.meta.pop("table_geometry_enriched_v3", None)
    session.meta.pop("table_geometry_enriched_v2", None)
    return True


def _sync_table_geometry_into_section_map(
    session: RewriteSession,
    paragraphs: list[dict[str, Any]],
) -> None:
    """Copy in_table / row / cell coordinates onto section_map paragraphs by id."""
    by_id = {
        str(item.get("paragraph_id") or ""): item
        for item in paragraphs
        if str(item.get("paragraph_id") or "")
    }
    if not by_id:
        return
    sections = list(getattr(session, "section_map", None) or [])
    for section in sections:
        for paragraph in list(section.get("paragraphs") or []):
            pid = str(paragraph.get("paragraph_id") or "")
            source = by_id.get(pid)
            if not source:
                continue
            paragraph["in_table"] = bool(source.get("in_table"))
            paragraph["table_index"] = int(
                source.get("table_index", -1) if source.get("table_index") is not None else -1
            )
            paragraph["row_index"] = int(
                source.get("row_index", -1) if source.get("row_index") is not None else -1
            )
            paragraph["cell_index"] = int(
                source.get("cell_index", -1) if source.get("cell_index") is not None else -1
            )
    session.section_map = sections

def _preview_document_state_digest(session: RewriteSession) -> dict[str, Any]:
    """Summarize the editable document state used by Generate (single source of truth)."""
    original = list((getattr(session, "original_document", None) or {}).get("paragraphs") or [])
    preview = list((session.ensure_preview().get("paragraphs") or []))
    original_by_id = {
        str(item.get("paragraph_id") or ""): str(item.get("text") or "")
        for item in original
        if str(item.get("paragraph_id") or "")
    }
    modified_ids: list[str] = []
    modified_sections: set[str] = set()
    rows: list[dict[str, str]] = []
    for paragraph in preview:
        pid = str(paragraph.get("paragraph_id") or "").strip()
        text = str(paragraph.get("text") or "")
        section_id = str(paragraph.get("section_id") or "").strip()
        rows.append({"paragraph_id": pid, "section_id": section_id, "text": text})
        if not pid:
            continue
        if original_by_id.get(pid) != text:
            modified_ids.append(pid)
            if section_id:
                modified_sections.add(section_id)
    digest = hashlib.sha1(
        json.dumps(rows, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return {
        "hash": digest,
        "paragraph_count": len(preview),
        "modified_paragraph_ids": modified_ids,
        "modified_section_count": len(modified_sections),
        "modified_section_ids": sorted(modified_sections),
        "accepted_count": len(session.accepted_changes or []),
        "manual_edit_sections": sorted(
            str(key) for key in dict((session.meta or {}).get("manual_edit_log") or {}).keys() if str(key)
        ),
    }


def _render_final_pdf_from_preview_docx(
    *,
    session: RewriteSession,
    report_dir: Path,
    preview_docx: Path,
) -> tuple[Path | None, str | None]:
    """Convert the serialized Final DOCX into Preview PDF (never use the uploaded source PDF)."""
    from document_reader import convert_docx_to_pdf, preview_pdf_is_usable

    if not preview_docx.is_file():
        return None, "Final preview DOCX was not found after Generate serialization."
    pdf_path = _preview_pdf_path(report_dir, session.run_id)
    _invalidate_preview_pdf_cache(report_dir, session.run_id)
    snapshot_path = preview_docx.with_suffix(".generate-snapshot.docx")
    with _preview_docx_lock(session.run_id):
        shutil.copy2(preview_docx, snapshot_path)
    try:
        converted = convert_docx_to_pdf(snapshot_path, prefer_speed=True)
    finally:
        with contextlib.suppress(Exception):
            snapshot_path.unlink(missing_ok=True)
    if not converted or not Path(converted).is_file():
        return None, "Install LibreOffice or Microsoft Word to enable PDF preview generation."
    try:
        if Path(converted).resolve() != pdf_path.resolve():
            shutil.copy2(converted, pdf_path)
    except Exception:
        pdf_path = Path(converted)
    if not preview_pdf_is_usable(pdf_path, None):
        with contextlib.suppress(Exception):
            pdf_path.unlink(missing_ok=True)
        return None, "Generated Preview PDF failed validation."
    return pdf_path, None


def _repair_nested_abstract_sections(session: RewriteSession) -> None:
    """Re-nest Abstract/Summary children flattened by older outline/rewrite paths."""
    from rewrite_engine.section_mapper import (
        _ABSTRACT_NESTED_TITLES,
        _ABSTRACT_PARENT_TITLES,
        _normalize_heading_key,
    )

    sections = list(session.section_map or [])
    if not sections:
        return
    changed = False
    active_parent_id: str | None = None
    for section in sections:
        heading_key = _normalize_heading_key(str(section.get("heading") or ""))
        sid = str(section.get("section_id") or "")
        if heading_key in _ABSTRACT_PARENT_TITLES:
            active_parent_id = sid
            section["heading_level"] = 1
            section["parent_id"] = None
            continue
        if heading_key in {
            "introduction",
            "materials and methods",
            "discussion",
            "references",
            "acknowledgments",
            "acknowledgements",
            "declarations",
            "title page",
        }:
            active_parent_id = None
            continue
        if (
            active_parent_id
            and heading_key in _ABSTRACT_NESTED_TITLES
            and (
                str(section.get("parent_id") or "") != active_parent_id
                or int(section.get("heading_level") or 1) <= 1
            )
        ):
            section["parent_id"] = active_parent_id
            section["heading_level"] = max(2, int(section.get("heading_level") or 2))
            changed = True
    if changed:
        session.section_map = sections


def _ensure_outline_nodes(session: RewriteSession) -> list[dict[str, Any]]:
    session.meta = dict(session.meta or {})
    structure_edited = bool(session.meta.get("outline_structure_edited"))
    nodes = list(session.meta.get("outline_nodes") or [])

    def _is_header_footer_node(node: dict[str, Any]) -> bool:
        source = str(node.get("source") or node.get("kind") or "").strip().lower()
        if source in {"header", "footer"}:
            return True
        sid = str(node.get("section_id") or node.get("id") or "").strip().lower()
        if sid in {"header-section", "footer-section"} or sid.startswith(("header-", "footer-")):
            return True
        heading = re.sub(r"\s+", " ", str(node.get("heading") or "")).strip().lower()
        if heading in {"header", "footer"}:
            return True
        pid = str(node.get("paragraph_id") or "").strip().lower()
        return pid.startswith(("p-header-", "p-footer-"))

    def _scrub_header_footer_sections() -> None:
        cleaned = []
        for section in list(session.section_map or []):
            probe = {
                "section_id": section.get("section_id"),
                "heading": section.get("heading"),
                "source": section.get("source"),
                "paragraph_id": (section.get("paragraph_ids") or [""])[0]
                if section.get("paragraph_ids")
                else "",
            }
            if not _is_header_footer_node(probe):
                cleaned.append(section)
        if len(cleaned) != len(list(session.section_map or [])):
            session.section_map = cleaned

    # Prefer hierarchical section_map so Title Page + nested children survive.
    if not structure_edited:
        _scrub_header_footer_sections()
        _repair_nested_abstract_sections(session)
        mapped = _build_outline_nodes_from_section_map(session)
        mapped = [node for node in mapped if not _is_header_footer_node(node)]
        if mapped:
            session.meta["outline_nodes"] = copy.deepcopy(mapped)
            selected = str((session.meta or {}).get("selected_section_id") or session.selected_section_id or "").strip()
            available = {str(item.get("section_id") or "") for item in mapped}
            if not selected or selected not in available:
                selected = str((mapped[0].get("section_id") if mapped else "") or "")
            session.meta["selected_section_id"] = selected
            session.selected_section_id = selected or None
            return mapped

        nodes = _build_outline_nodes_from_preview(session)
        nodes = [node for node in nodes if not _is_header_footer_node(node)]
        _rebuild_section_map_from_outline(session, nodes)
        session.meta["outline_nodes"] = copy.deepcopy(nodes)
        selected = str((session.meta or {}).get("selected_section_id") or session.selected_section_id or "").strip()
        available = {str(item.get("section_id") or "") for item in nodes}
        if not selected or selected not in available:
            selected = str((nodes[0].get("section_id") if nodes else "") or "")
        session.meta["selected_section_id"] = selected
        session.selected_section_id = selected or None
        return nodes

    nodes = [node for node in nodes if not _is_header_footer_node(node)]
    if nodes:
        # Normalize legacy node payloads into canonical section IDs.
        normalized: list[dict[str, Any]] = []
        old_to_section: dict[str, str] = {}
        used: set[str] = set()
        for node in nodes:
            item = dict(node)
            old_id = str(item.get("id") or "").strip()
            section_id = str(item.get("section_id") or old_id).strip()
            if not section_id:
                paragraph_seed = str(item.get("paragraph_id") or uuid.uuid4().hex)
                section_id = f"sec_{hashlib.sha1(paragraph_seed.encode('utf-8')).hexdigest()[:8]}"
            if section_id in used:
                section_id = f"sec_{uuid.uuid4().hex[:8]}"
            used.add(section_id)
            if old_id:
                old_to_section[old_id] = section_id
            item["section_id"] = section_id
            item["id"] = section_id
            heading = str(item.get("heading") or "").strip()
            item["heading"] = heading or "Untitled Section"
            if not str(item.get("source_text") or "").strip():
                number = str(item.get("number") or "").strip()
                item["source_text"] = f"{number} {item['heading']}".strip()
            normalized.append(item)
        for item in normalized:
            parent = str(item.get("parent_id") or "").strip()
            item["parent_id"] = old_to_section.get(parent, parent) or None
        nodes = normalized
    if not nodes:
        nodes = _build_outline_nodes_from_section_map(session) or _build_outline_nodes_from_preview(session)
        nodes = [node for node in nodes if not _is_header_footer_node(node)]
    # Do not renumber or rewrite preview headings on read. Structure actions
    # explicitly renumber after insert/delete/move/rename.
    _rebuild_section_map_from_outline(session, nodes)
    session.meta["outline_nodes"] = copy.deepcopy(nodes)
    selected = str((session.meta or {}).get("selected_section_id") or session.selected_section_id or "").strip()
    available = {str(item.get("section_id") or "") for item in nodes}
    if not selected or selected not in available:
        selected = str((nodes[0].get("section_id") if nodes else "") or "")
    session.meta["selected_section_id"] = selected
    session.selected_section_id = selected or None
    return nodes


def _outline_subtree_range(nodes: list[dict[str, Any]], index: int) -> tuple[int, int]:
    level = int(nodes[index].get("level", 1) or 1)
    end = index
    for pos in range(index + 1, len(nodes)):
        if int(nodes[pos].get("level", 1) or 1) <= level:
            break
        end = pos
    return index, end


def _paragraph_insert_index_for_node(nodes: list[dict[str, Any]], paragraphs: list[dict[str, Any]], node_index: int, *, place: str) -> int:
    para_index = {str(item.get("paragraph_id") or ""): idx for idx, item in enumerate(paragraphs)}
    node = nodes[node_index]
    current = para_index.get(str(node.get("paragraph_id") or ""), 0)
    if place == "above":
        return current
    if place == "below":
        _, end = _outline_subtree_range(nodes, node_index)
        if end + 1 < len(nodes):
            next_id = str(nodes[end + 1].get("paragraph_id") or "")
            return para_index.get(next_id, len(paragraphs))
        return len(paragraphs)
    return len(paragraphs)


def _new_outline_node(session: RewriteSession, *, parent_id: str | None, level: int) -> dict[str, Any]:
    suffix = uuid.uuid4().hex[:8]
    paragraph_id = f"p-outline-{suffix}"
    node_id = f"sec_{uuid.uuid4().hex[:8]}"
    return {
        "id": node_id,
        "section_id": node_id,
        "parent_id": parent_id,
        "level": level,
        "number": "",
        "heading": "New Section",
        "paragraph_id": paragraph_id,
    }


def _insert_heading_paragraph(session: RewriteSession, node: dict[str, Any], index: int) -> None:
    paragraphs = list((session.ensure_preview().get("paragraphs") or []))
    level = min(6, max(1, int(node.get("level", 1) or 1)))
    section_id = str(node.get("section_id") or session.selected_section_ids[0] if session.selected_section_ids else "section-001")
    heading_paragraph_id = str(node.get("paragraph_id") or "")
    body_paragraph_id = f"{heading_paragraph_id}-body"
    paragraph = {
        "paragraph_id": heading_paragraph_id,
        "paragraph_number": 0,
        "text": f"{node.get('number', '')} {node.get('heading', 'New Section')}".strip(),
        "style_name": f"Heading {level}",
        "is_heading": True,
        "section_id": section_id,
        "block_type": "text",
        "page_number": 1,
    }
    body_paragraph = {
        "paragraph_id": body_paragraph_id,
        "paragraph_number": 0,
        "text": "",
        "style_name": "Normal",
        "is_heading": False,
        "section_id": section_id,
        "block_type": "text",
        "page_number": 1,
    }
    insert_at = max(0, min(index, len(paragraphs)))
    paragraphs.insert(insert_at, paragraph)
    paragraphs.insert(insert_at + 1, body_paragraph)
    session.preview_document = {"paragraphs": paragraphs}


def _content_text_from_block(block: dict[str, Any]) -> str:
    text = str(block.get("text") or block.get("content") or "").strip()
    if text:
        return text
    html = str(block.get("html") or "").strip()
    if not html:
        return ""
    # Keep fallback conversion simple and safe.
    cleaned = re.sub(r"<\s*br\s*/?\s*>", "\n", html, flags=re.I)
    cleaned = re.sub(r"</\s*p\s*>", "\n", cleaned, flags=re.I)
    cleaned = re.sub(r"<[^>]+>", "", cleaned)
    return re.sub(r"\s+\n", "\n", cleaned).strip()


def _save_authored_image_data_url(session: RewriteSession, data_url: str, report_dir: Path) -> str:
    payload = str(data_url or "").strip()
    match = re.match(r"^data:image/([a-zA-Z0-9.+-]+);base64,(.+)$", payload)
    if not match:
        raise ValueError("Image block contains an invalid data URL.")
    ext = match.group(1).lower().replace("jpeg", "jpg")
    b64 = match.group(2)
    raw = base64.b64decode(b64, validate=True)
    session.meta = dict(session.meta or {})
    evidence_dir = Path(str(session.meta.get("rewrite_evidence_dir") or (report_dir / session.run_id / "rewrite_assets")))
    evidence_dir.mkdir(parents=True, exist_ok=True)
    filename = f"authored-{uuid.uuid4().hex[:10]}.{ext}"
    target = evidence_dir / filename
    target.write_bytes(raw)
    return str(target.resolve())


def _insert_authored_section_content(
    session: RewriteSession,
    *,
    node: dict[str, Any],
    index: int,
    content_blocks: list[dict[str, Any]],
    report_dir: Path,
) -> None:
    paragraphs = list((session.ensure_preview().get("paragraphs") or []))
    level = min(6, max(1, int(node.get("level", 1) or 1)))
    section_id = str(node.get("section_id") or "")
    heading_paragraph_id = str(node.get("paragraph_id") or "")
    heading = str(node.get("heading") or "New Section").strip() or "New Section"
    heading_paragraph = {
        "paragraph_id": heading_paragraph_id,
        "paragraph_number": 0,
        "text": f"{node.get('number', '')} {heading}".strip(),
        "style_name": f"Heading {level}",
        "is_heading": True,
        "section_id": section_id,
        "block_type": "text",
        "page_number": 1,
    }
    authored: list[dict[str, Any]] = [heading_paragraph]
    block_count = 0
    for block in list(content_blocks or []):
        if not isinstance(block, dict):
            continue
        block_type = str(block.get("type") or block.get("block_type") or "paragraph").strip().lower()
        if block_type == "image":
            image_path = str(block.get("image_path") or "").strip()
            data_url = str(block.get("data_url") or "").strip()
            if not image_path and data_url:
                try:
                    image_path = _save_authored_image_data_url(session, data_url, report_dir)
                except Exception:
                    logger.exception("Could not persist authored image for section %s", section_id)
                    image_path = ""
            caption = str(block.get("caption") or block.get("image_caption") or "").strip()
            if image_path:
                block_count += 1
                authored.append(
                    {
                        "paragraph_id": f"{heading_paragraph_id}-img-{block_count}",
                        "paragraph_number": 0,
                        "text": caption or "[Image]",
                        "style_name": "Normal",
                        "is_heading": False,
                        "section_id": section_id,
                        "block_type": "image",
                        "image_path": image_path,
                        "image_caption": caption,
                        "image_width": float(block.get("image_width", 0.0) or 0.0),
                        "image_height": float(block.get("image_height", 0.0) or 0.0),
                        "page_number": 1,
                    }
                )
            continue
        text = _content_text_from_block(block)
        if not text:
            continue
        block_count += 1
        authored.append(
            {
                "paragraph_id": f"{heading_paragraph_id}-body-{block_count}",
                "paragraph_number": 0,
                "text": text,
                "style_name": "Normal",
                "is_heading": False,
                "section_id": section_id,
                "block_type": "text",
                "page_number": 1,
            }
        )
    if len(authored) == 1:
        authored.append(
            {
                "paragraph_id": f"{heading_paragraph_id}-body-1",
                "paragraph_number": 0,
                "text": "",
                "style_name": "Normal",
                "is_heading": False,
                "section_id": section_id,
                "block_type": "text",
                "page_number": 1,
            }
        )
    insert_at = max(0, min(index, len(paragraphs)))
    paragraphs[insert_at:insert_at] = authored
    session.preview_document = {"paragraphs": paragraphs}


def _renumber_consecutive_plain_list_markers(
    paragraphs: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Fix LLM/plain-text runs that all start with ``1.`` into ``1. 2. 3. …``.

    When Enhance returns blank-line-separated items each labeled ``1.``, save/export
    used to keep every marker as 1. Renumber contiguous numbered paragraphs.
    """
    number_re = re.compile(r"^(\s*)(\d+)([.)])(\s+)(.*)$", flags=re.DOTALL)
    index = 0
    while index < len(paragraphs):
        para = paragraphs[index]
        if (
            not isinstance(para, dict)
            or para.get("is_heading")
            or str(para.get("block_type") or "").lower() in {"image", "table"}
            or para.get("in_table")
        ):
            index += 1
            continue
        match = number_re.match(str(para.get("text") or ""))
        if not match:
            index += 1
            continue
        run: list[tuple[int, re.Match[str]]] = [(index, match)]
        cursor = index + 1
        while cursor < len(paragraphs):
            nxt = paragraphs[cursor]
            if (
                not isinstance(nxt, dict)
                or nxt.get("is_heading")
                or str(nxt.get("block_type") or "").lower() in {"image", "table"}
                or nxt.get("in_table")
            ):
                break
            nxt_match = number_re.match(str(nxt.get("text") or ""))
            if not nxt_match:
                break
            run.append((cursor, nxt_match))
            cursor += 1
        if len(run) >= 2:
            for seq, (idx, item_match) in enumerate(run, start=1):
                paragraphs[idx] = {
                    **paragraphs[idx],
                    "text": (
                        f"{item_match.group(1)}{seq}{item_match.group(3)}"
                        f"{item_match.group(4)}{item_match.group(5)}"
                    ),
                }
        index = cursor if cursor > index else index + 1
    return paragraphs


def _build_authored_body_paragraphs(
    session: RewriteSession,
    *,
    section_id: str,
    paragraph_id_seed: str,
    content_blocks: list[dict[str, Any]],
    report_dir: Path,
) -> list[dict[str, Any]]:
    authored: list[dict[str, Any]] = []
    block_count = 0
    for block in list(content_blocks or []):
        if not isinstance(block, dict):
            continue
        block_type = str(block.get("type") or block.get("block_type") or "paragraph").strip().lower()
        if block_type == "image":
            image_path = str(block.get("image_path") or "").strip()
            data_url = str(block.get("data_url") or "").strip()
            if not image_path and data_url:
                try:
                    image_path = _save_authored_image_data_url(session, data_url, report_dir)
                except Exception:
                    logger.exception("Could not persist authored image during section edit for %s", section_id)
                    image_path = ""
            if not image_path:
                continue
            caption = str(block.get("caption") or block.get("image_caption") or "").strip()
            block_count += 1
            authored.append(
                {
                    "paragraph_id": f"{paragraph_id_seed}-body-{block_count}",
                    "paragraph_number": 0,
                    "text": caption or "[Image]",
                    "style_name": "Normal",
                    "is_heading": False,
                    "section_id": section_id,
                    "block_type": "image",
                    "image_path": image_path,
                    "image_caption": caption,
                    "image_width": float(block.get("image_width", 0.0) or 0.0),
                    "image_height": float(block.get("image_height", 0.0) or 0.0),
                    "page_number": 1,
                }
            )
            continue
        if block_type == "table":
            table_index = int(block.get("table_index", 0) if block.get("table_index") is not None else 0)
            rows = block.get("rows") if isinstance(block.get("rows"), list) else []
            for row_index, row in enumerate(rows):
                cells = row if isinstance(row, list) else []
                for cell_index, cell in enumerate(cells):
                    if isinstance(cell, dict):
                        cell_text = str(cell.get("text") or "")
                        paragraph_id = str(cell.get("paragraph_id") or "").strip()
                    else:
                        cell_text = str(cell or "")
                        paragraph_id = ""
                    lines = cell_text.split("\n") if cell_text else [""]
                    for line in lines:
                        block_count += 1
                        authored.append(
                            {
                                "paragraph_id": paragraph_id or f"{paragraph_id_seed}-body-{block_count}",
                                "paragraph_number": 0,
                                "text": str(line or "").strip(),
                                "style_name": "Normal",
                                "is_heading": False,
                                "section_id": section_id,
                                "block_type": "text",
                                "page_number": 1,
                                "in_table": True,
                                "table_index": table_index,
                                "row_index": int(row_index),
                                "cell_index": int(cell_index),
                            }
                        )
                        paragraph_id = ""  # only first line keeps original id
            continue
        text = _content_text_from_block(block)
        if not text and not bool(block.get("in_table")):
            continue
        block_count += 1
        authored.append(
            {
                "paragraph_id": str(block.get("paragraph_id") or f"{paragraph_id_seed}-body-{block_count}"),
                "paragraph_number": 0,
                "text": text,
                "style_name": "Normal",
                "is_heading": False,
                "section_id": section_id,
                "block_type": "text",
                "page_number": 1,
                "in_table": bool(block.get("in_table")),
                "table_index": int(block.get("table_index", -1) if block.get("table_index") is not None else -1),
                "row_index": int(block.get("row_index", -1) if block.get("row_index") is not None else -1),
                "cell_index": int(block.get("cell_index", -1) if block.get("cell_index") is not None else -1),
            }
        )
    if not authored:
        authored.append(
            {
                "paragraph_id": f"{paragraph_id_seed}-body-1",
                "paragraph_number": 0,
                "text": "",
                "style_name": "Normal",
                "is_heading": False,
                "section_id": section_id,
                "block_type": "text",
                "page_number": 1,
            }
        )
    return _renumber_consecutive_plain_list_markers(authored)


def _remove_section_paragraph_block(session: RewriteSession, nodes: list[dict[str, Any]], start_index: int, end_index: int) -> None:
    paragraphs = list((session.ensure_preview().get("paragraphs") or []))
    para_index = {str(item.get("paragraph_id") or ""): idx for idx, item in enumerate(paragraphs)}
    start_para = str(nodes[start_index].get("paragraph_id") or "")
    start = para_index.get(start_para, -1)
    if start < 0:
        return
    after = end_index + 1
    if after < len(nodes):
        next_para = str(nodes[after].get("paragraph_id") or "")
        stop = para_index.get(next_para, len(paragraphs))
    else:
        stop = len(paragraphs)
    if stop <= start:
        stop = start + 1
    del paragraphs[start:stop]
    session.preview_document = {"paragraphs": paragraphs}


class RewriteSessionStartRequest(BaseModel):
    run_id: str
    selected_issues: list[dict[str, Any]] = Field(default_factory=list)


class RewriteDecisionRequest(BaseModel):
    suggestion_id: str
    decision: str = Field(pattern="^(accept|reject)$")
    user_id: str | None = None


class RewriteStructureRequest(BaseModel):
    action: str = Field(
        pattern="^(insert_above|insert_below|add_subsection|rename|delete|move_up|move_down|undo)$"
    )
    section_id: str | None = None
    heading: str | None = None
    content_blocks: list[dict[str, Any]] = Field(default_factory=list)


class RewriteStructureSelectRequest(BaseModel):
    section_id: str


class RewriteSectionAnalyzeRequest(BaseModel):
    section_id: str
    force: bool = False
    draft_heading: str | None = None
    draft_content_blocks: list[dict[str, Any]] = Field(default_factory=list)
    user_instruction: str | None = None


class RewriteSectionEnhanceRequest(BaseModel):
    section_id: str
    user_instruction: str
    draft_heading: str | None = None
    draft_content_blocks: list[dict[str, Any]] = Field(default_factory=list)


class RewriteSectionSaveRequest(BaseModel):
    section_id: str
    heading: str | None = None
    content_blocks: list[dict[str, Any]] = Field(default_factory=list)


class RewriteSectionSuggestionActionRequest(BaseModel):
    section_id: str
    action: Literal["apply", "reject", "apply_all"]
    suggestion_id: str | None = None


def create_rewrite_router(
    *,
    upload_dir: Path,
    report_dir: Path,
    validate_run_id,
    uploaded_document_path,
    source_docx_for_apply,
    require_server_llm_config,
    dev_session_store=None,
    dev_session_enabled=None,
) -> APIRouter:
    store = SuggestionStore(report_dir / "rewrite_sessions")

    def _dev_session_active() -> bool:
        return dev_session_store is not None and bool(dev_session_enabled and dev_session_enabled())

    def _build_original_document(entries: list[dict[str, Any]], sections: list[dict[str, Any]]) -> dict[str, Any]:
        paragraph_to_section = {}
        for section in sections:
            for paragraph in section.get("paragraphs", []):
                paragraph_to_section[str(paragraph.get("paragraph_id"))] = str(section.get("section_id"))
        paragraphs = []
        for entry in entries:
            paragraph_number = int(entry.get("paragraph_number", 0) or 0)
            if not paragraph_number:
                continue
            paragraph_id = f"p-{paragraph_number}"
            block_type = str(entry.get("block_type", "") or "text").strip() or "text"
            text = str(entry.get("text", "") or "").strip()
            if not text and block_type != "image":
                continue
            paragraphs.append(
                {
                    "paragraph_id": paragraph_id,
                    "paragraph_number": paragraph_number,
                    "text": text,
                    "style_name": str(entry.get("style_name", "") or ""),
                    "outline_level": entry.get("outline_level"),
                    "heading_level": (
                        int(entry.get("heading_level") or 0)
                        if entry.get("heading_level") is not None
                        else (
                            max(1, int(entry.get("outline_level") or 0) + 1)
                            if entry.get("is_heading") and entry.get("outline_level") is not None
                            else 0
                        )
                    ),
                    "number_label": str(entry.get("number_label", "") or ""),
                    "is_heading": bool(entry.get("is_heading")),
                    "section_id": paragraph_to_section.get(paragraph_id),
                    "block_type": block_type,
                    "image_path": str(entry.get("image_path", "") or ""),
                    "image_caption": str(entry.get("image_caption", "") or ""),
                    "image_width": float(entry.get("image_width", 0.0) or 0.0),
                    "image_height": float(entry.get("image_height", 0.0) or 0.0),
                    "image_order": int(entry.get("image_order", 0) or 0),
                    "page_number": int(entry.get("page_number", 0) or 0),
                    "in_table": bool(entry.get("in_table")),
                    "table_index": int(entry.get("table_index", -1) if entry.get("table_index") is not None else -1),
                    "row_index": int(entry.get("row_index", -1) if entry.get("row_index") is not None else -1),
                    "cell_index": int(entry.get("cell_index", -1) if entry.get("cell_index") is not None else -1),
                }
            )
        # Include synthetic header/footer/template paragraphs owned only by section_map.
        seen = {str(item.get("paragraph_id") or "") for item in paragraphs}
        for section in sections:
            section_id = str(section.get("section_id") or "")
            for paragraph in section.get("paragraphs") or []:
                paragraph_id = str(paragraph.get("paragraph_id") or "")
                if not paragraph_id or paragraph_id in seen:
                    continue
                seen.add(paragraph_id)
                paragraphs.append(
                    {
                        **copy.deepcopy(paragraph),
                        "section_id": section_id or paragraph.get("section_id"),
                    }
                )
        return {"paragraphs": paragraphs}

    def _normalize_section_heading_key(value: str) -> str:
        text = re.sub(r"\s+", " ", str(value or "")).strip().lower()
        text = re.sub(r"^\d+(?:\.\d+)*\.?\s*", "", text)
        text = text.rstrip(":").strip()
        text = text.replace("&", " and ")
        text = re.sub(r"\s+", " ", text).strip()
        aliases = {
            "summary": "abstract",
            "executive summary": "abstract",
            "method": "methods",
            # Keep materials and methods distinct from abstract "Methods".
            "findings": "results",
            "conclusion": "conclusions",
            "bibliography": "references",
            "acknowledgements": "acknowledgments",
            "author's contributions": "author contributions",
            "authors contributions": "author contributions",
            "conflicts of interest": "competing interests",
            "conflict of interest": "competing interests",
            "declaration of interests": "competing interests",
            "data availability": "availability of data and materials",
            "data sharing": "availability of data and materials",
            "objective": "objectives",
            "background/objectives": "objectives",
            "background / objectives": "objectives",
            "background and objectives": "objectives",
            "aims": "objectives",
            "aim": "objectives",
        }
        return aliases.get(text, text)

    def _section_body_paragraphs(section: dict[str, Any]) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for paragraph in list(section.get("paragraphs") or []):
            if paragraph.get("is_heading"):
                continue
            text = str(paragraph.get("text") or "").strip()
            block_type = str(paragraph.get("block_type") or "text").strip() or "text"
            if not text and block_type != "image":
                continue
            # Skip template [placeholder] lines so they are not treated as content.
            if text.startswith("[") and text.endswith("]") and len(text) < 400:
                continue
            rows.append(copy.deepcopy(paragraph))
        return rows

    def _rewrite_manuscript_to_template(
        manuscript_sections: list[dict[str, Any]],
        template_sections: list[dict[str, Any]],
        *,
        next_paragraph_number: int = 0,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
        """Build edit outline from manuscript sections that also exist in the template.

        Hierarchy and display names come from the manuscript. Only headings whose
        normalized keys intersect the publication template are kept for rewrite.
        Preview still fills the template document with those matched bodies.
        """
        template_keys = {
            _normalize_section_heading_key(str(section.get("heading") or ""))
            for section in template_sections
            if _normalize_section_heading_key(str(section.get("heading") or ""))
        }
        template_keys.add("title page")

        title_page = None
        rewritten: list[dict[str, Any]] = []
        paragraphs: list[dict[str, Any]] = []
        para_n = int(next_paragraph_number or 0)
        match_count = 0
        section_id_remap: dict[str, str] = {}
        children_by_parent: dict[str, list[dict[str, Any]]] = {}
        for section in manuscript_sections:
            parent = str(section.get("parent_id") or "")
            if parent:
                children_by_parent.setdefault(parent, []).append(section)

        def section_key(section: dict[str, Any]) -> str:
            return _normalize_section_heading_key(str(section.get("heading") or ""))

        def key_in_template(key: str) -> bool:
            return bool(key) and key in template_keys

        def section_or_descendant_matches(section: dict[str, Any]) -> bool:
            key = section_key(section)
            if key_in_template(key):
                return True
            sid = str(section.get("section_id") or "")
            return any(
                section_or_descendant_matches(child)
                for child in children_by_parent.get(sid, [])
            )

        def append_paragraph(payload: dict[str, Any]) -> dict[str, Any]:
            nonlocal para_n
            para_n += 1
            item = copy.deepcopy(payload)
            item["paragraph_id"] = f"p-{para_n}"
            item["paragraph_number"] = para_n
            paragraphs.append(item)
            return item

        def add_section(
            *,
            heading: str,
            body_rows: list[dict[str, Any]],
            source: str = "manuscript",
            heading_level: int = 1,
            parent_id: str | None = None,
            section_id: str | None = None,
            emit_heading_paragraph: bool = True,
            allow_empty_body: bool = False,
            original_section_id: str | None = None,
            matched: bool = False,
        ) -> dict[str, Any]:
            nonlocal match_count
            sid = section_id or f"section-{len(rewritten) + 1:03d}"
            if original_section_id:
                section_id_remap[str(original_section_id)] = sid
            body_paras: list[dict[str, Any]] = []
            if emit_heading_paragraph:
                heading_para = append_paragraph(
                    {
                        "text": heading,
                        "style_name": f"Heading {min(6, max(1, heading_level))}",
                        "outline_level": max(0, heading_level - 1),
                        "heading_level": heading_level,
                        "is_heading": True,
                        "section_id": sid,
                        "block_type": "text",
                        "page_number": 1,
                        "source": source,
                    }
                )
                body_paras.append(heading_para)
            if body_rows:
                if matched:
                    match_count += 1
                for row in body_rows:
                    payload = {**row, "section_id": sid, "source": source}
                    if payload.get("is_heading"):
                        payload["heading_level"] = int(
                            payload.get("heading_level") or heading_level or 2
                        )
                        payload["style_name"] = (
                            payload.get("style_name")
                            or f"Heading {payload['heading_level']}"
                        )
                    else:
                        payload["is_heading"] = False
                    body_paras.append(append_paragraph(payload))
            elif not allow_empty_body:
                pass
            section = {
                "section_id": sid,
                "heading": heading,
                "parent_id": parent_id,
                "heading_level": heading_level,
                "source": source,
                "template_only": False,
                "template_matched": bool(matched),
                "paragraph_ids": [str(item.get("paragraph_id") or "") for item in body_paras],
                "paragraphs": body_paras,
                "original_text": "\n\n".join(
                    str(item.get("text") or "")
                    for item in body_paras
                    if not item.get("is_heading")
                ),
            }
            rewritten.append(section)
            return section

        for section in manuscript_sections:
            heading = re.sub(r"\s+", " ", str(section.get("heading") or "")).strip()
            key = _normalize_section_heading_key(heading)
            if key in {"title page", "header", "footer"} or heading.lower() == "title page":
                title_page = section
                break

        if title_page:
            title_rows = _section_body_paragraphs(title_page)
            if not title_rows:
                title_rows = [
                    row
                    for row in list(title_page.get("paragraphs") or [])
                    if str(row.get("text") or "").strip()
                ]
            add_section(
                heading="Title Page",
                body_rows=title_rows,
                source="manuscript",
                heading_level=1,
                section_id="section-title-page",
                emit_heading_paragraph=False,
                original_section_id=str(title_page.get("section_id") or "") or None,
                matched=True,
            )

        manuscript_top = [
            section
            for section in manuscript_sections
            if section is not title_page
            and (
                int(section.get("heading_level") or 1) <= 1
                and not section.get("parent_id")
            )
        ]
        if not manuscript_top:
            manuscript_top = [
                section
                for section in manuscript_sections
                if section is not title_page
                and _normalize_section_heading_key(str(section.get("heading") or ""))
                not in {"title page", "header", "footer"}
            ]

        for ms_section in manuscript_top:
            heading = re.sub(r"\s+", " ", str(ms_section.get("heading") or "")).strip()
            if not heading:
                continue
            key = _normalize_section_heading_key(heading)
            if key in {"header", "footer", "title page"}:
                continue
            if not section_or_descendant_matches(ms_section):
                continue
            ms_id = str(ms_section.get("section_id") or "")
            ms_children = [
                child
                for child in children_by_parent.get(ms_id, [])
                if section_or_descendant_matches(child)
            ]
            parent_matched = key_in_template(key)
            parent = add_section(
                heading=heading,
                body_rows=_section_body_paragraphs(ms_section) if parent_matched else [],
                source="manuscript",
                heading_level=max(1, int(ms_section.get("heading_level") or 1)),
                allow_empty_body=bool(ms_children),
                original_section_id=ms_id or None,
                matched=parent_matched,
            )
            parent_id = str(parent.get("section_id") or "")
            for child in ms_children:
                child_heading = re.sub(
                    r"\s+", " ", str(child.get("heading") or "")
                ).strip()
                if not child_heading:
                    continue
                child_key = _normalize_section_heading_key(child_heading)
                child_matched = key_in_template(child_key)
                if not child_matched and not section_or_descendant_matches(child):
                    continue
                add_section(
                    heading=child_heading,
                    body_rows=_section_body_paragraphs(child) if child_matched else [],
                    source="manuscript",
                    heading_level=max(2, int(child.get("heading_level") or 2)),
                    parent_id=parent_id,
                    original_section_id=str(child.get("section_id") or "") or None,
                    matched=child_matched,
                )

        emitted_original = set(section_id_remap.keys())
        if title_page and title_page.get("section_id"):
            emitted_original.add(str(title_page.get("section_id")))
        for section in manuscript_sections:
            sid = str(section.get("section_id") or "")
            if not sid or sid in emitted_original:
                continue
            heading = re.sub(r"\s+", " ", str(section.get("heading") or "")).strip()
            key = _normalize_section_heading_key(heading)
            if not heading or key in {"title page", "header", "footer"}:
                continue
            if not section_or_descendant_matches(section):
                continue
            parent_orig = str(section.get("parent_id") or "")
            mapped_parent = section_id_remap.get(parent_orig) if parent_orig else None
            matched = key_in_template(key)
            add_section(
                heading=heading,
                body_rows=_section_body_paragraphs(section) if matched else [],
                source="manuscript",
                heading_level=max(
                    1 if not mapped_parent else 2,
                    int(section.get("heading_level") or (2 if mapped_parent else 1)),
                ),
                parent_id=mapped_parent,
                original_section_id=sid,
                matched=matched,
            )

        matched_keys = sorted(
            {
                _normalize_section_heading_key(str(item.get("heading") or ""))
                for item in rewritten
                if item.get("template_matched")
                and _normalize_section_heading_key(str(item.get("heading") or ""))
            }
        )
        stats = {
            "matched_sections": match_count,
            "matched_section_keys": matched_keys,
            "template_section_keys": sorted(template_keys),
            "template_only_sections": 0,
            "total_sections": len(rewritten),
            "outline_source": "manuscript_intersect_template",
        }
        return rewritten, paragraphs, stats

    def _extract_template_gap_sections(
        template_sections: list[dict[str, Any]],
        manuscript_sections: list[dict[str, Any]],
        *,
        next_paragraph_number: int,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
        """Return template-only sections + paragraphs to append for editing."""
        manuscript_keys = {
            _normalize_section_heading_key(str(section.get("heading") or ""))
            for section in manuscript_sections
            if _normalize_section_heading_key(str(section.get("heading") or ""))
        }
        gap_sections: list[dict[str, Any]] = []
        gap_paragraphs: list[dict[str, Any]] = []
        para_n = int(next_paragraph_number or 0)
        for index, section in enumerate(template_sections, start=1):
            heading = re.sub(r"\s+", " ", str(section.get("heading") or "")).strip()
            key = _normalize_section_heading_key(heading)
            if not key or key in manuscript_keys:
                continue
            if key in {"header", "footer"}:
                continue
            section_id = f"template-section-{index:03d}"
            para_n += 1
            heading_pid = f"p-{para_n}"
            body_parts = [
                str(item.get("text") or "").strip()
                for item in (section.get("paragraphs") or [])
                if str(item.get("text") or "").strip() and not item.get("is_heading")
            ]
            body_text = "\n\n".join(body_parts).strip() or (
                f"[Template section — draft content for “{heading}”.]"
            )
            gap_paragraphs.append(
                {
                    "paragraph_id": heading_pid,
                    "paragraph_number": para_n,
                    "text": heading,
                    "style_name": "Heading 1",
                    "outline_level": 0,
                    "heading_level": 1,
                    "is_heading": True,
                    "section_id": section_id,
                    "block_type": "text",
                    "page_number": 1,
                    "source": "template",
                }
            )
            para_n += 1
            body_pid = f"p-{para_n}"
            gap_paragraphs.append(
                {
                    "paragraph_id": body_pid,
                    "paragraph_number": para_n,
                    "text": body_text,
                    "style_name": "Normal",
                    "outline_level": None,
                    "heading_level": 0,
                    "is_heading": False,
                    "section_id": section_id,
                    "block_type": "text",
                    "page_number": 1,
                    "source": "template",
                }
            )
            gap_sections.append(
                {
                    "section_id": section_id,
                    "heading": heading,
                    "source": "template",
                    "template_only": True,
                    "paragraph_ids": [heading_pid, body_pid],
                    "paragraphs": [gap_paragraphs[-2], gap_paragraphs[-1]],
                }
            )
        return gap_sections, gap_paragraphs, para_n

    def _extract_document_header_footer(path: Path) -> dict[str, str]:
        """Best-effort header/footer text from DOCX or PDF for preview banding."""
        result = {"header_text": "", "footer_text": ""}
        suffix = path.suffix.lower()
        try:
            if suffix == ".docx":
                from docx import Document

                doc = Document(str(path))
                header_parts: list[str] = []
                footer_parts: list[str] = []
                for section in doc.sections:
                    for paragraph in section.header.paragraphs:
                        text = re.sub(r"\s+", " ", str(paragraph.text or "")).strip()
                        if text:
                            header_parts.append(text)
                    for paragraph in section.footer.paragraphs:
                        text = re.sub(r"\s+", " ", str(paragraph.text or "")).strip()
                        if text:
                            footer_parts.append(text)
                result["header_text"] = " | ".join(dict.fromkeys(header_parts))[:240]
                result["footer_text"] = " | ".join(dict.fromkeys(footer_parts))[:240]
            elif suffix == ".pdf":
                import pdfplumber

                with pdfplumber.open(str(path)) as pdf:
                    if not pdf.pages:
                        return result
                    page = pdf.pages[0]
                    words = page.extract_words() or []
                    if not words:
                        return result
                    height = float(page.height or 0) or 1.0
                    top_limit = height * 0.08
                    bottom_limit = height * 0.92
                    header_words = [
                        str(w.get("text") or "")
                        for w in words
                        if float(w.get("top", 0) or 0) <= top_limit
                    ]
                    footer_words = [
                        str(w.get("text") or "")
                        for w in words
                        if float(w.get("top", 0) or 0) >= bottom_limit
                    ]
                    result["header_text"] = " ".join(header_words).strip()[:240]
                    result["footer_text"] = " ".join(footer_words).strip()[:240]
        except Exception:
            logger.exception("Could not extract header/footer from %s", path)
        return result

    def _background_refresh_preview_pdf(session_id: str) -> None:
        """Regenerate the PDF preview without blocking API responses."""
        logger.info("Background PDF refresh started for session %s", session_id)
        t_bg = time.perf_counter()
        try:
            session = store.load(session_id)
            source_path = uploaded_document_path(session.run_id)
            # DOCX working copy is only needed for native DOCX uploads (DOCX→PDF path).
            # PDF uploads use rewrite_engine.pdf_review and must not go through DOCX convert.
            # Template conversion sessions refresh from preview_document (template styles),
            # even when the manuscript itself was a PDF.
            if _is_template_conversion_session(session):
                preview_docx = _preview_docx_path(report_dir, session.run_id)
                _export_session_preview_docx(session, preview_docx)
                session.meta = dict(session.meta or {})
                session.meta["preview_docx_path"] = str(preview_docx.resolve())
                session.meta["preview_applied_count"] = len(session.accepted_changes or [])
                session.touch()
                store.save(session)
            elif source_path.suffix.lower() != ".pdf":
                _ensure_working_preview_docx(
                    session=session,
                    report_dir=report_dir,
                    uploaded_document_path=uploaded_document_path,
                    source_docx_for_apply=source_docx_for_apply,
                )
            # Reload so Accepts that landed while this task was queued are included.
            session = store.load(session_id)
            accepted_before = len(session.accepted_changes or [])
            t0 = time.perf_counter()
            pdf_path, error = _ensure_preview_pdf(
                session,
                report_dir=report_dir,
                source_path=source_path,
                force_refresh=True,
            )
            render_ms = (time.perf_counter() - t0) * 1000.0
            session = store.load(session_id)
            session.meta = dict(session.meta or {})
            session.meta["preview_pdf_refreshing"] = False
            if pdf_path and pdf_path.is_file():
                # Keep soft fallback warnings from the PDF review pipeline; only
                # clear when reflow succeeded cleanly.
                if (session.meta.get("preview_pdf_pipeline") or "") != "pdf_source_fallback":
                    session.meta.pop("preview_pdf_error", None)
            elif error:
                # Conversion workspace can preview via DOCX HTML without LibreOffice/Word.
                if "LibreOffice" in str(error) and _is_template_conversion_session(session):
                    session.meta.pop("preview_pdf_error", None)
                    session.meta["preview_pdf_optional"] = str(error)
                else:
                    session.meta["preview_pdf_error"] = error
            session.touch()
            store.save(session)
            logger.info(
                "Background PDF refresh finished for session %s ready=%s render_ms=%.1f total_ms=%.1f",
                session_id,
                bool(pdf_path and pdf_path.is_file()),
                render_ms,
                (time.perf_counter() - t_bg) * 1000.0,
            )
            # If more Accepts arrived during render, queue one more refresh.
            accepted_after = len(session.accepted_changes or [])
            if accepted_after > accepted_before:
                _schedule_preview_pdf_refresh(session_id, background_tasks=None)
        except Exception:
            logger.exception("Background PDF refresh failed for session %s", session_id)
            try:
                session = store.load(session_id)
                session.meta = dict(session.meta or {})
                session.meta["preview_pdf_refreshing"] = False
                session.meta["preview_pdf_error"] = "PDF preview generation failed. Retrying automatically."
                session.touch()
                store.save(session)
            except Exception:
                logger.exception("Could not clear PDF refresh flag for session %s", session_id)

    def _background_prewarm_pdf_review_model(session_id: str) -> None:
        """Parse uploaded PDF into the reflow model so first Accept is fast."""
        try:
            session = store.load(session_id)
            source_path = uploaded_document_path(session.run_id)
            if source_path.suffix.lower() != ".pdf" or not source_path.is_file():
                return
            from rewrite_engine.pdf_review import ensure_pdf_review_model

            ensure_pdf_review_model(
                source_pdf=source_path,
                report_dir=report_dir,
                run_id=session.run_id,
            )
            logger.info("PDF review model prewarmed for session %s", session_id)
        except Exception:
            logger.exception("PDF review model prewarm failed for session %s", session_id)

    def _background_attach_pdf_images(session_id: str) -> None:
        """Rasterize PDF figures into session assets after the workspace is already open."""
        try:
            session = store.load(session_id)
            source_path = uploaded_document_path(session.run_id)
            if source_path.suffix.lower() != ".pdf" or not source_path.is_file():
                return
            evidence_dir = Path(
                str(session.meta.get("rewrite_evidence_dir") or (_resolve_rewrite_evidence_dir(upload_dir, report_dir, session.run_id)))
            )
            evidence_dir.mkdir(parents=True, exist_ok=True)
            entries = read_document(str(source_path), evidence_dir, align_pages=False)
            by_para = {
                int(item.get("paragraph_number") or 0): item
                for item in entries
                if int(item.get("paragraph_number") or 0) > 0 and str(item.get("block_type") or "") == "image"
            }
            if not by_para:
                return
            updated = 0
            for doc_key in ("original_document", "preview_document"):
                document = getattr(session, doc_key, None) or {}
                paragraphs = list(document.get("paragraphs") or [])
                changed = False
                for paragraph in paragraphs:
                    para_n = int(paragraph.get("paragraph_number") or 0)
                    source = by_para.get(para_n)
                    if not source:
                        continue
                    image_path = str(source.get("image_path") or "").strip()
                    if not image_path:
                        continue
                    if str(paragraph.get("block_type") or "") != "image":
                        paragraph["block_type"] = "image"
                    paragraph["image_path"] = image_path
                    paragraph["image_caption"] = str(
                        source.get("image_caption") or paragraph.get("image_caption") or "Image"
                    )
                    paragraph["image_width"] = float(source.get("image_width") or 0.0)
                    paragraph["image_height"] = float(source.get("image_height") or 0.0)
                    changed = True
                    updated += 1
                if changed:
                    if doc_key == "original_document":
                        session.original_document = {"paragraphs": paragraphs}
                    else:
                        session.preview_document = {"paragraphs": paragraphs}
            # Mirror into section_map paragraphs.
            for section in session.section_map or []:
                for paragraph in section.get("paragraphs") or []:
                    para_n = int(paragraph.get("paragraph_number") or 0)
                    source = by_para.get(para_n)
                    if not source:
                        continue
                    image_path = str(source.get("image_path") or "").strip()
                    if not image_path:
                        continue
                    paragraph["block_type"] = "image"
                    paragraph["image_path"] = image_path
            session.meta = dict(session.meta or {})
            session.meta["pdf_images_ready"] = True
            session.touch()
            store.save(session)
            logger.info("Attached %s PDF image assets for session %s", updated, session_id)
        except Exception:
            logger.exception("PDF image attachment failed for session %s", session_id)

    def _background_prewarm_source_pdf(session_id: str) -> None:
        """Convert the original DOCX to PDF once for the middle-pane viewer."""
        logger.info("Background source PDF prewarm started for session %s", session_id)
        try:
            session = store.load(session_id)
            source_path = uploaded_document_path(session.run_id)
            pdf_path, error = _ensure_source_pdf(
                report_dir=report_dir,
                run_id=session.run_id,
                source_path=source_path,
            )
            session.meta = dict(session.meta or {})
            if pdf_path and pdf_path.is_file():
                session.meta["source_pdf_ready"] = True
                session.meta.pop("source_pdf_error", None)
            else:
                session.meta["source_pdf_ready"] = False
                if error:
                    session.meta["source_pdf_error"] = error
            session.touch()
            store.save(session)
            logger.info(
                "Background source PDF prewarm finished for session %s ready=%s",
                session_id,
                bool(pdf_path and pdf_path.is_file()),
            )
        except Exception:
            logger.exception("Background source PDF prewarm failed for session %s", session_id)

    def _background_prewarm_preview_html(session_id: str) -> None:
        """Render and cache the embedded DOCX HTML preview before the workspace opens."""
        logger.info("Background DOCX preview prewarm started for session %s", session_id)
        try:
            session = store.load(session_id)
            _get_or_render_preview_html(
                session,
                report_dir=report_dir,
                uploaded_document_path=uploaded_document_path,
                source_docx_for_apply=source_docx_for_apply,
                embedded=True,
            )
            session.touch()
            store.save(session)
            logger.info("Background DOCX preview prewarm finished for session %s", session_id)
        except Exception:
            logger.exception("Background DOCX preview prewarm failed for session %s", session_id)

    def _background_prewarm_source_html(session_id: str) -> None:
        """Render and cache the original uploaded document for the middle viewer."""
        logger.info("Background source DOCX prewarm started for session %s", session_id)
        try:
            session = store.load(session_id)
            source_path = uploaded_document_path(session.run_id)
            if source_path.suffix.lower() != ".docx":
                return
            _get_or_render_source_html(
                session,
                report_dir=report_dir,
                uploaded_document_path=uploaded_document_path,
                source_docx_for_apply=source_docx_for_apply,
                embedded=True,
            )
            session.touch()
            store.save(session)
            logger.info("Background source DOCX prewarm finished for session %s", session_id)
        except Exception:
            logger.exception("Background source DOCX prewarm failed for session %s", session_id)

    def _schedule_preview_pdf_refresh(
        session_id: str,
        *,
        background_tasks: BackgroundTasks | None = None,
        session_already_marked: bool = False,
    ) -> bool:
        """Queue PDF generation if not already running. Returns True when scheduled."""
        try:
            session = store.load(session_id)
        except FileNotFoundError:
            return False
        refresh_started = float((session.meta or {}).get("preview_pdf_refresh_started", 0) or 0)
        if (session.meta or {}).get("preview_pdf_refreshing") and not session_already_marked:
            # Keep the lock for the full LibreOffice/Word budget so Accept/poll
            # cannot stack overlapping converters (that caused 30+ minute waits).
            if refresh_started and (time.time() - refresh_started) < 600:
                return False
            session.meta = dict(session.meta or {})
            session.meta["preview_pdf_refreshing"] = False
        if not session_already_marked:
            session.meta = dict(session.meta or {})
            session.meta["preview_pdf_refreshing"] = True
            session.meta["preview_pdf_refresh_started"] = time.time()
            session.meta.pop("preview_pdf_error", None)
            session.touch()
            store.save(session)
        elif not (session.meta or {}).get("preview_pdf_refreshing"):
            # Accept path marked pending then something cleared it — re-arm.
            session.meta = dict(session.meta or {})
            session.meta["preview_pdf_refreshing"] = True
            session.meta["preview_pdf_refresh_started"] = time.time()
            session.touch()
            store.save(session)
        if background_tasks is not None:
            background_tasks.add_task(_background_refresh_preview_pdf, session_id)
        else:
            threading.Thread(
                target=_background_refresh_preview_pdf,
                args=(session_id,),
                daemon=True,
                name=f"rewrite-pdf-refresh-{session_id}",
            ).start()
        return True

    @router.post("/session/start-conversion")
    async def start_conversion_session(
        background_tasks: BackgroundTasks,
        document: UploadFile = File(...),
        template: UploadFile = File(...),
    ):
        """Manuscript + template upload → interactive rewrite workspace (skips analyze checklist)."""
        document_name = Path(str(document.filename or "manuscript.docx")).name
        template_name = Path(str(template.filename or "template.docx")).name
        document_suffix = Path(document_name).suffix.lower()
        template_suffix = Path(template_name).suffix.lower()
        if document_suffix not in {".docx", ".pdf"}:
            raise HTTPException(status_code=400, detail="Manuscript must be a .docx or .pdf file.")
        if template_suffix not in {".docx", ".pdf"}:
            raise HTTPException(status_code=400, detail="Template must be a .docx or .pdf file.")

        run_id = uuid.uuid4().hex[:10]
        run_dir = report_dir / run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        upload_dir.mkdir(parents=True, exist_ok=True)
        source_path = upload_dir / f"{run_id}{document_suffix}"
        # Preserve original filename for UI; keep on-disk key as run_id + suffix for path helpers.
        display_name = document_name
        template_path = run_dir / f"publication_template{template_suffix}"

        try:
            document_bytes = await document.read()
            template_bytes = await template.read()
            if not document_bytes:
                raise HTTPException(status_code=400, detail="Manuscript file is empty.")
            if not template_bytes:
                raise HTTPException(status_code=400, detail="Template file is empty.")
            if len(document_bytes) > 100 * 1024 * 1024 or len(template_bytes) > 100 * 1024 * 1024:
                raise HTTPException(status_code=400, detail="Each file must be 100MB or smaller.")
            source_path.write_bytes(document_bytes)
            template_path.write_bytes(template_bytes)

            evidence_dir = _resolve_rewrite_evidence_dir(upload_dir, report_dir, run_id)
            is_pdf = source_path.suffix.lower() == ".pdf"
            if is_pdf:
                # Parse the uploaded PDF directly (no PDF→DOCX). Skip evidence_dir so we do
                # not rasterize every embedded figure — that alone can take 1–2+ minutes and
                # trips the client timeout. Figures can still be added later via the workspace.
                entries = await asyncio.to_thread(
                    lambda: read_document(str(source_path), None, align_pages=False)
                )
                apply_source = source_path
            else:
                apply_source = source_docx_for_apply(source_path, run_id)
                entries = await asyncio.to_thread(
                    lambda: read_document(str(apply_source), evidence_dir, align_pages=False)
                )
            sections = build_section_map(entries)
            selected_section_ids = [
                str(section.get("section_id") or "").strip()
                for section in sections
                if str(section.get("section_id") or "").strip()
            ]
            if not selected_section_ids:
                raise HTTPException(
                    status_code=400,
                    detail="Could not map manuscript sections. Try a .docx with clear headings.",
                )
            original_document = _build_original_document(entries, sections)

            # Keep manuscript section names/hierarchy for the editor outline.
            # The publication template is used for Preview styling (fonts/colors), not outline labels.
            template_gap_sections: list[dict[str, Any]] = []
            header_footer = {"header_text": "", "footer_text": ""}
            conversion_stats: dict[str, Any] = {}
            try:
                template_entries = await asyncio.to_thread(
                    lambda: read_document(str(template_path), None, align_pages=False)
                )
                template_sections = build_section_map(template_entries)
                rewritten_sections, rewritten_paragraphs, conversion_stats = _rewrite_manuscript_to_template(
                    sections,
                    template_sections,
                )
                if rewritten_sections and rewritten_paragraphs:
                    sections = rewritten_sections
                    selected_section_ids = [
                        str(section.get("section_id") or "").strip()
                        for section in sections
                        if str(section.get("section_id") or "").strip()
                    ]
                    original_document = {"paragraphs": rewritten_paragraphs}
                    # Matched-only rewrite: do not inject template-gap draft sections.
                    template_gap_sections = []
                else:
                    # Keep manuscript as-is when template alignment yields nothing.
                    template_gap_sections = []
                header_footer = await asyncio.to_thread(
                    lambda: _extract_document_header_footer(template_path)
                )
                if not header_footer.get("header_text") and not header_footer.get("footer_text"):
                    header_footer = await asyncio.to_thread(
                        lambda: _extract_document_header_footer(source_path)
                    )
            except Exception:
                logger.exception("Template rewrite failed; continuing with manuscript only")

            session = RewriteSession(
                session_id=uuid.uuid4().hex[:12],
                run_id=run_id,
                filename=display_name,
                original_document=original_document,
                section_map=sections,
                selected_checklist_items=[],
                selected_section_ids=selected_section_ids,
                issue_to_sections={},
                selected_section_id=selected_section_ids[0] if selected_section_ids else None,
                preview_document=copy.deepcopy(original_document),
            )
            session.meta = {
                "rewrite_evidence_dir": str(evidence_dir.resolve()),
                "suggestions_generating": False,
                "selected_section_id": selected_section_ids[0] if selected_section_ids else None,
                "conversion_mode": "manuscript_to_publication",
                "publication_template_path": str(template_path.resolve()),
                "publication_template_name": template_name,
                "manuscript_filename": display_name,
                "manuscript_source_path": str(source_path.resolve()),
                "template_aligned": True,
                "template_rewrite_stats": conversion_stats,
                "template_section_keys": list(
                    (conversion_stats or {}).get("template_section_keys") or []
                ),
                "matched_section_keys": list(
                    (conversion_stats or {}).get("matched_section_keys") or []
                ),
                "template_gap_sections": [
                    {
                        "section_id": item.get("section_id"),
                        "heading": item.get("heading"),
                        "source": "template",
                        "template_only": True,
                    }
                    for item in template_gap_sections
                ],
                "preview_header_text": str(header_footer.get("header_text") or ""),
                "preview_footer_text": str(header_footer.get("footer_text") or ""),
            }
            if source_path.suffix.lower() == ".pdf":
                session.meta["source_pdf_ready"] = True
            # Always serialize the template-aligned rewrite (never the raw upload) for Preview.
            preview_docx = _preview_docx_path(report_dir, run_id)
            await asyncio.to_thread(lambda: _export_session_preview_docx(session, preview_docx))
            session.meta["preview_docx_path"] = str(preview_docx.resolve())
            session.meta["preview_applied_count"] = 0
            session.meta["final_docx_source"] = "template_aligned_preview"
            _ensure_outline_nodes(session)
            template_ids = {
                str(item.get("section_id") or "")
                for item in template_gap_sections
                if str(item.get("section_id") or "")
            }
            section_by_id = {
                str(item.get("section_id") or ""): item
                for item in (session.section_map or [])
                if str(item.get("section_id") or "")
            }
            for node in list(session.meta.get("outline_nodes") or []):
                sid = str(node.get("section_id") or "")
                section = section_by_id.get(sid) or {}
                source = str(section.get("source") or node.get("source") or "")
                if sid in template_ids or section.get("template_only"):
                    node["template_only"] = True
                    node["source"] = "template"
                    node["badge"] = "Template"
                elif source in {"header", "footer"}:
                    node["source"] = source
                    node["kind"] = source
                    node["badge"] = source.title()
                if section.get("parent_id") and not node.get("parent_id"):
                    node["parent_id"] = section.get("parent_id")
                if section.get("heading_level"):
                    node["level"] = int(section.get("heading_level") or node.get("level") or 1)
                # Keep Title Page from parenting body chapters in the outline UI.
                parent = section_by_id.get(str(node.get("parent_id") or ""))
                if parent and str(parent.get("heading") or "").strip().lower() == "title page":
                    node["parent_id"] = None
                    node["level"] = 1
            # Prefer manuscript header/footer text for preview bands when present.
            for kind in ("header", "footer"):
                meta_section = section_by_id.get(f"{kind}-section")
                if not meta_section:
                    continue
                body = "\n".join(
                    str(p.get("text") or "")
                    for p in (meta_section.get("paragraphs") or [])
                    if not p.get("is_heading") and str(p.get("text") or "").strip()
                ).strip()
                if body:
                    session.meta[f"preview_{kind}_text"] = body[:400]

            # Build Final Preview PDF from the rewritten document immediately.
            pdf_path, pdf_error = await asyncio.to_thread(
                lambda: _render_final_pdf_from_preview_docx(
                    session=session,
                    report_dir=report_dir,
                    preview_docx=preview_docx,
                )
            )
            ready = bool(pdf_path and Path(pdf_path).is_file())
            session.meta["final_preview_ready"] = ready
            session.meta["preview_stale"] = not ready
            if ready:
                session.meta["final_preview_generated_at"] = time.time()
                session.meta["preview_pdf_token"] = int(session.meta.get("preview_pdf_token") or 0) + 1
                session.meta.pop("preview_pdf_error", None)
            elif pdf_error:
                session.meta["preview_pdf_error"] = str(pdf_error)
            store.save(session)
            if source_path.suffix.lower() == ".pdf":
                background_tasks.add_task(_background_prewarm_pdf_review_model, session.session_id)
                background_tasks.add_task(_background_attach_pdf_images, session.session_id)
            else:
                background_tasks.add_task(_background_prewarm_source_pdf, session.session_id)
            if not ready:
                _schedule_preview_pdf_refresh(session.session_id, background_tasks=background_tasks)
            if _dev_session_active():
                with contextlib.suppress(Exception):
                    dev_session_store.link_rewrite_session(
                        run_id,
                        rewrite_session_id=session.session_id,
                        preview_document=session.preview_document,
                    )
        except HTTPException:
            raise
        except Exception as exc:
            logger.exception("Failed to start manuscript conversion session")
            raise HTTPException(
                status_code=500,
                detail=f"Could not start conversion workspace: {exc}",
            ) from exc

        return {
            "session_id": session.session_id,
            "run_id": session.run_id,
            "filename": session.filename,
            "template_name": template_name,
            "selected_section_ids": session.selected_section_ids,
            "conversion_mode": "manuscript_to_publication",
            "workspace_url": f"/static/rewrite_workspace.html?session_id={session.session_id}",
        }

    @router.post("/session/start")
    async def start_rewrite_session(request: RewriteSessionStartRequest, background_tasks: BackgroundTasks):
        run_id = validate_run_id(request.run_id)
        selected_issues = list(request.selected_issues or [])
        if not selected_issues:
            raise HTTPException(status_code=400, detail="Select at least one checklist item to start rewrite.")

        source_path = uploaded_document_path(run_id)
        if source_path.suffix.lower() not in {".docx", ".pdf"}:
            raise HTTPException(status_code=400, detail="Interactive rewrite currently supports DOCX and PDF uploads.")

        try:
            apply_source = source_docx_for_apply(source_path, run_id)
            evidence_dir = _resolve_rewrite_evidence_dir(upload_dir, report_dir, run_id)
            # Skip DOCX→PDF page alignment — it alone can take 20–60s on large PDFs.
            entries = await asyncio.to_thread(
                lambda: read_document(str(apply_source), evidence_dir, align_pages=False)
            )
            selected_issues = _remap_checklist_issues_to_docx_entries(selected_issues, entries)
            sections = build_section_map(entries)
            issue_to_sections = map_issues_to_sections(sections, selected_issues)
            selected_section_ids = sorted(
                {section_id for section_ids in issue_to_sections.values() for section_id in section_ids}
            )
            if not selected_section_ids:
                raise HTTPException(
                    status_code=400,
                    detail="Selected checklist items could not be mapped to document sections.",
                )
            original_document = _build_original_document(entries, sections)
            session = RewriteSession(
                session_id=uuid.uuid4().hex[:12],
                run_id=run_id,
                filename=source_path.name,
                original_document=original_document,
                section_map=sections,
                selected_checklist_items=selected_issues,
                selected_section_ids=selected_section_ids,
                issue_to_sections=issue_to_sections,
                selected_section_id=(selected_section_ids[0] if selected_section_ids else None),
                preview_document=copy.deepcopy(original_document),
            )
            session.meta = {
                "rewrite_evidence_dir": str(evidence_dir.resolve()),
                "suggestions_generating": True,
                "selected_section_id": (selected_section_ids[0] if selected_section_ids else None),
            }
            if source_path.suffix.lower() == ".pdf":
                # Uploaded PDF is already the original viewer source — no DOCX→PDF prewarm.
                session.meta["source_pdf_ready"] = True
            preview_docx = _sync_preview_docx_from_source(
                session=session,
                source_path=apply_source,
                report_dir=report_dir,
            )
            store.save(session)
            # For PDF uploads, show the source PDF until the first Accept; converting the
            # working DOCX to PDF on open races suggestion generation and feels "stuck".
            if source_path.suffix.lower() == ".pdf":
                # Seed review PDF from the upload so the right pane opens instantly.
                preview_pdf = _preview_pdf_path(report_dir, run_id)
                if not preview_pdf.is_file():
                    with contextlib.suppress(Exception):
                        shutil.copy2(source_path, preview_pdf)
                session.meta["preview_pdf_token"] = 0
                session.meta["preview_pdf_pipeline"] = "pdf_review_reflow"
                store.save(session)
                background_tasks.add_task(_background_prewarm_pdf_review_model, session.session_id)
            else:
                _schedule_preview_pdf_refresh(session.session_id, background_tasks=background_tasks)
                background_tasks.add_task(_background_prewarm_source_pdf, session.session_id)
            background_tasks.add_task(_background_generate_suggestions, session.session_id)
            if _dev_session_active():
                dev_session_store.link_rewrite_session(
                    run_id,
                    rewrite_session_id=session.session_id,
                    preview_document=session.preview_document,
                )
        except HTTPException:
            raise
        except Exception as exc:
            logger.exception("Failed to start rewrite session")
            raise HTTPException(status_code=500, detail=f"Could not start rewrite session: {exc}") from exc

        return {
            "session_id": session.session_id,
            "run_id": session.run_id,
            "filename": session.filename,
            "selected_section_ids": session.selected_section_ids,
            "sections": [section for section in session.section_map if section["section_id"] in session.selected_section_ids],
            "suggestions_generated": False,
        }

    @router.get("/session/{session_id}/assets/{filename}")
    async def get_rewrite_asset(session_id: str, filename: str):
        try:
            session = store.load(session_id)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        meta = session.to_dict().get("meta") or {}
        evidence_dir = Path(str(meta.get("rewrite_evidence_dir") or "")).resolve()
        if not evidence_dir.exists():
            raise HTTPException(status_code=404, detail="Rewrite assets directory not found.")
        candidate = (evidence_dir / filename).resolve()
        if evidence_dir not in candidate.parents and candidate != evidence_dir:
            raise HTTPException(status_code=400, detail="Invalid asset path.")
        if not candidate.is_file():
            raise HTTPException(status_code=404, detail="Asset not found.")
        return _cached_image_response(candidate, filename=filename)

    async def _generate_and_save_suggestions(session: RewriteSession) -> list[dict[str, Any]]:
        from rewrite_pipeline.env_verify import last_verification, rewrite_settings
        from rewrite_pipeline.diagnostics import summarize_session_diagnostics

        settings = rewrite_settings()
        llm_config = None
        llm_mode = "blocked"
        generation_token = uuid.uuid4().hex[:10]
        session.meta = dict(session.meta or {})
        session.meta["generation_token"] = generation_token
        session.meta["suggestions_generating"] = True
        session.touch()
        store.save(session)
        try:
            llm_config = require_server_llm_config()
            llm_mode = "llm"
        except Exception as exc:
            logger.error(
                "LLM Configuration Failed for session %s: %s — rewrite generation blocked (no silent fallback).",
                session.session_id,
                exc,
            )
            session.meta = dict(session.meta or {})
            session.meta["suggestions_generating"] = False
            session.meta["llm_mode"] = "blocked"
            session.meta["suggestions_error"] = (
                "LLM Configuration Failed. "
                f"Reason: {exc}. "
                "Suggested Fix: set AZURE_OPENAI_* or OPENAI_* in .env and restart. "
                f"Verification: {last_verification() or {}}"
            )
            session.suggestions_generated = True
            session.llm_suggestions = []
            session.failed_suggestions = []
            session.touch()
            store.save(session)
            if settings.get("require_llm", True):
                return []
            raise

        if settings.get("require_llm", True):
            verification = last_verification()
            if verification and verification.get("require_llm") and verification.get("healthy") is False:
                if not (llm_config and llm_config.get("api_key")):
                    session.meta = dict(session.meta or {})
                    session.meta["llm_mode"] = "blocked"
                    session.meta["suggestions_error"] = verification.get("banner") or "LLM unhealthy"
                    session.suggestions_generated = True
                    session.llm_suggestions = []
                    session.failed_suggestions = []
                    store.save(session)
                    return []

        sections = [
            section
            for section in session.section_map
            if str(section.get("section_id")) in set(session.selected_section_ids)
        ]
        meta = session.to_dict().get("meta") or {}
        evidence_dir = str(meta.get("rewrite_evidence_dir") or "") or None

        def _progress(done: int, total: int) -> None:
            try:
                live = store.load(session.session_id)
                live_token = str((live.meta or {}).get("generation_token") or "")
                if live_token and live_token != generation_token:
                    logger.info(
                        "Skipping stale progress write session_id=%s storage=SuggestionStore.llm_suggestions "
                        "generation_token=%s disk_token=%s",
                        session.session_id,
                        generation_token,
                        live_token,
                    )
                    return
                # Meta-only progress update — never regress llm_suggestions from a stale snapshot.
                live.meta = dict(live.meta or {})
                live.meta["suggestions_generating"] = True
                live.meta["suggestions_progress"] = {"done": int(done), "total": int(total)}
                live.meta["llm_mode"] = llm_mode
                live.meta["generation_token"] = generation_token
                live.meta.pop("suggestions_error", None)
                # Keep whichever suggestion list is newer/non-empty.
                if session.llm_suggestions and (
                    not live.llm_suggestions
                    or len(session.llm_suggestions) > len(live.llm_suggestions)
                ):
                    live.llm_suggestions = list(session.llm_suggestions)
                store.save(live)
                logger.debug(
                    "suggestion_progress session_id=%s done=%s/%s storage=SuggestionStore(%s) count=%s",
                    session.session_id,
                    done,
                    total,
                    store._session_path(session.session_id),
                    len(live.llm_suggestions or []),
                )
            except Exception:
                logger.debug("Could not persist suggestion progress for %s", session.session_id, exc_info=True)

        reviewed_before = [
            item
            for item in (session.llm_suggestions or [])
            if str(item.get("status") or "").lower() in {"accepted", "rejected"}
        ]
        try:
            session.llm_suggestions = await generate_rewrite_suggestions(
                sections=sections,
                issues=session.selected_checklist_items,
                issue_to_sections=session.issue_to_sections,
                llm_config=llm_config,
                evidence_dir=evidence_dir,
                progress_callback=_progress,
                document_id=str(session.run_id or ""),
            )
        except Exception as exc:
            logger.exception("Rewrite pipeline generation failed for %s", session.session_id)
            session.meta = dict(session.meta or {})
            session.meta["suggestions_generating"] = False
            session.meta["llm_mode"] = "blocked"
            session.meta["suggestions_error"] = f"Rewrite pipeline failed: {exc}"
            session.suggestions_generated = True
            session.llm_suggestions = []
            session.failed_suggestions = []
            store.save(session)
            return []

        from rewrite_pipeline.suggestion_filter import partition_suggestions, summarize_rewrite_filter

        generated_all = list(session.llm_suggestions or [])
        if reviewed_before:
            reviewed_ids = {str(item.get("suggestion_id") or "") for item in reviewed_before}
            fresh = [
                item
                for item in generated_all
                if str(item.get("suggestion_id") or "") not in reviewed_ids
            ]
            generated_all = reviewed_before + fresh
        # Stable IDs: keep last occurrence per suggestion_id (latest generation wins).
        deduped: dict[str, dict[str, Any]] = {}
        for item in generated_all:
            key = str(item.get("suggestion_id") or "").strip()
            if not key:
                key = f"anon-{len(deduped)}"
            deduped[key] = item
        generated_all = list(deduped.values())
        for item in generated_all:
            if not str(item.get("status") or "").strip():
                item["status"] = "pending"

        validated, failed = partition_suggestions(generated_all)
        session.llm_suggestions = validated
        session.failed_suggestions = failed
        for item in session.llm_suggestions:
            logger.info(
                "suggestion_persisted session_id=%s suggestion_id=%s status=%s "
                "storage=SuggestionStore.llm_suggestions path=%s llm_called=%s fallback=%s",
                session.session_id,
                item.get("suggestion_id"),
                item.get("status"),
                store._session_path(session.session_id),
                item.get("llm_called"),
                item.get("fallback"),
            )
        for item in session.failed_suggestions:
            logger.info(
                "suggestion_failed_partitioned session_id=%s suggestion_id=%s status=%s "
                "failed_stage=%s reason=%s",
                session.session_id,
                item.get("suggestion_id"),
                item.get("status"),
                item.get("failed_stage"),
                str(item.get("failure_reason") or "")[:160],
            )
        # Only commit if this generation still owns the session (prevents concurrent wipe).
        try:
            live = store.load(session.session_id)
            live_token = str((live.meta or {}).get("generation_token") or "")
            if live_token and live_token != generation_token:
                logger.error(
                    "Aborting suggestion commit session_id=%s generation_token=%s disk_token=%s "
                    "storage=SuggestionStore.llm_suggestions — another generate superseded this run",
                    session.session_id,
                    generation_token,
                    live_token,
                )
                # Keep in-memory session aligned with disk so API responses aren't lying.
                session.llm_suggestions = list(live.llm_suggestions or [])
                session.failed_suggestions = list(live.failed_suggestions or [])
                session.accepted_changes = list(live.accepted_changes or [])
                session.rejected_changes = list(live.rejected_changes or [])
                session.preview_document = live.preview_document or session.preview_document
                session.audit_log = list(live.audit_log or [])
                session.meta = dict(live.meta or {})
                session.suggestions_generated = bool(live.suggestions_generated)
                return list(session.llm_suggestions)
            # Preserve any accepts/rejects that landed while we were generating.
            live_reviewed = [
                item
                for item in (live.llm_suggestions or [])
                if str(item.get("status") or "").lower() in {"accepted", "rejected"}
            ]
            if live_reviewed:
                reviewed_ids = {str(item.get("suggestion_id") or "") for item in live_reviewed}
                fresh = [
                    item
                    for item in session.llm_suggestions
                    if str(item.get("suggestion_id") or "") not in reviewed_ids
                ]
                session.llm_suggestions = live_reviewed + fresh
                session.accepted_changes = list(live.accepted_changes or session.accepted_changes)
                session.rejected_changes = list(live.rejected_changes or session.rejected_changes)
                session.preview_document = live.preview_document or session.preview_document
                session.audit_log = list(live.audit_log or session.audit_log)
        except FileNotFoundError:
            pass

        filter_summary = summarize_rewrite_filter(
            validated=list(session.llm_suggestions or []),
            failed=list(session.failed_suggestions or []),
        )
        session.suggestions_generated = True
        session.meta = dict(session.meta or {})
        session.meta["suggestions_generating"] = False
        session.meta["llm_mode"] = llm_mode
        session.meta["pipeline"] = "rewrite_pipeline"
        session.meta["generation_token"] = generation_token
        session.meta["diagnostics_summary"] = summarize_session_diagnostics(
            list(session.llm_suggestions or []),
            failed_suggestions=list(session.failed_suggestions or []),
        )
        session.meta["rewrite_filter_summary"] = {
            key: value for key, value in filter_summary.items() if key != "failed_suggestions"
        }
        session.meta["suggestions_progress"] = {
            "done": len(generated_all),
            "total": len(generated_all),
            "validated": len(session.llm_suggestions or []),
            "failed": len(session.failed_suggestions or []),
        }
        session.meta["suggestion_store"] = "RewriteSession.llm_suggestions"
        session.meta.pop("needs_regeneration", None)
        if not session.llm_suggestions:
            mapped = sum(len(v or []) for v in (session.issue_to_sections or {}).values())
            session.meta["suggestions_error"] = (
                "No editable rewrite suggestions were produced. "
                f"Checklist items={len(session.selected_checklist_items or [])}, "
                f"mapped section links={mapped}, "
                f"failed_validation={len(session.failed_suggestions or [])}."
            )
        session.touch()
        store.save(session)
        logger.info(
            "suggestions_committed session_id=%s validated=%s failed=%s "
            "storage=SuggestionStore.llm_suggestions path=%s ids=%s",
            session.session_id,
            len(session.llm_suggestions),
            len(session.failed_suggestions or []),
            store._session_path(session.session_id),
            [str(i.get("suggestion_id")) for i in session.llm_suggestions[:20]],
        )
        return session.llm_suggestions

    async def _mark_suggestions_failed(session_id: str, exc: Exception) -> None:
        """Always clear the generating flag so the UI does not poll forever."""
        try:
            session = store.load(session_id)
            session.meta = dict(session.meta or {})
            session.meta["suggestions_generating"] = False
            session.meta["suggestions_error"] = str(exc)[:500]
            # Mark complete so the workspace stops waiting; keep any partial suggestions.
            session.suggestions_generated = True
            if not isinstance(session.llm_suggestions, list):
                session.llm_suggestions = []
            session.touch()
            store.save(session)
        except Exception:
            logger.exception("Could not mark suggestion generation failed for session %s", session_id)

    async def _background_generate_suggestions(session_id: str) -> None:
        logger.info("Background suggestion generation started for session %s", session_id)
        async with _session_generation_lock(session_id):
            try:
                session = store.load(session_id)
                if session.suggestions_generated:
                    session.meta = dict(session.meta or {})
                    session.meta["suggestions_generating"] = False
                    session.meta.pop("suggestions_error", None)
                    store.save(session)
                    return
                await _generate_and_save_suggestions(session)
                logger.info(
                    "Background suggestion generation finished for session %s (%s suggestions)",
                    session_id,
                    len(session.llm_suggestions),
                )
            except Exception as exc:
                logger.exception("Background suggestion generation failed for session %s", session_id)
                await _mark_suggestions_failed(session_id, exc)

    @router.post("/session/{session_id}/generate")
    async def generate_suggestions(
        session_id: str,
        force: bool = Query(False, description="Regenerate even if suggestions already exist."),
    ):
        async with _session_generation_lock(session_id):
            try:
                session = store.load(session_id)
            except FileNotFoundError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            if force:
                # Keep accepted/rejected history, but rebuild pending edit options.
                accepted_ids = {
                    str(item.get("suggestion_id") or "")
                    for item in (session.accepted_changes or [])
                    if item.get("suggestion_id")
                }
                rejected_ids = {
                    str(item.get("suggestion_id") or "")
                    for item in (session.rejected_changes or [])
                    if item.get("suggestion_id")
                }
                session.suggestions_generated = False
                session.llm_suggestions = [
                    item
                    for item in (session.llm_suggestions or [])
                    if str(item.get("suggestion_id") or "") in accepted_ids
                    or str(item.get("suggestion_id") or "") in rejected_ids
                    or str(item.get("status") or "").lower() in {"accepted", "rejected"}
                ]
                session.failed_suggestions = []
                session.meta = dict(session.meta or {})
                session.meta["suggestions_generating"] = False
                session.meta["generation_token"] = uuid.uuid4().hex[:10]
                session.meta.pop("suggestions_error", None)
                store.save(session)
                logger.info(
                    "force_regenerate session_id=%s kept=%s storage=SuggestionStore.llm_suggestions token=%s",
                    session_id,
                    len(session.llm_suggestions),
                    session.meta.get("generation_token"),
                )
            if session.suggestions_generated and not force:
                session = _ensure_suggestion_partition(session, store)
                return {
                    "session_id": session.session_id,
                    "suggestion_count": len(session.llm_suggestions),
                    "validated_suggestions": session.llm_suggestions,
                    "suggestions": session.llm_suggestions,
                    "failed_suggestion_count": len(session.failed_suggestions or []),
                    "available_actions": sorted(
                        {item["action"] for item in session.llm_suggestions if item.get("action")}
                    ),
                }
            # Inside the lock a concurrent generate cannot be in-flight; ignore stale flag.
            try:
                session.meta = dict(session.meta or {})
                session.meta["suggestions_generating"] = True
                session.meta.pop("suggestions_error", None)
                store.save(session)
                await _generate_and_save_suggestions(session)
            except Exception as exc:
                logger.exception("Suggestion generation failed")
                await _mark_suggestions_failed(session_id, exc)
                raise HTTPException(status_code=500, detail=f"Suggestion generation failed: {exc}") from exc

            return {
                "session_id": session.session_id,
                "suggestion_count": len(session.llm_suggestions),
                "validated_suggestions": session.llm_suggestions,
                "suggestions": session.llm_suggestions,
                "failed_suggestion_count": len(session.failed_suggestions or []),
                "available_actions": sorted(
                    {item["action"] for item in session.llm_suggestions if item.get("action")}
                ),
            }

    @router.get("/session/latest")
    async def get_latest_rewrite_session():
        """Convenience endpoint for devSession: return the most recent rewrite session id."""
        sessions = store.list_sessions()
        if not sessions:
            raise HTTPException(status_code=404, detail="No rewrite sessions found.")
        latest = max(sessions, key=lambda item: str(item.get("updated_at") or item.get("created_at") or ""))
        return {"session_id": latest.get("session_id"), "run_id": latest.get("run_id"), "updated_at": latest.get("updated_at")}

    @router.get("/session/{session_id}")
    async def get_rewrite_session(session_id: str, include_blocks: bool = Query(False)):
        try:
            session = store.load(session_id)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        session = _recover_stale_suggestion_generation(session, store)
        # Interrupted empty sessions must regenerate — do not leave users on a dead empty store.
        if (
            session.suggestions_generated
            and not (session.llm_suggestions or [])
            and not (session.meta or {}).get("suggestions_generating")
        ):
            err = str((session.meta or {}).get("suggestions_error") or "")
            if (session.meta or {}).get("needs_regeneration") or _looks_like_interrupted_generation(err):
                session.suggestions_generated = False
                session.meta = dict(session.meta or {})
                session.meta["needs_regeneration"] = True
                session.meta["suggestions_error"] = (
                    "Suggestion generation was interrupted. Regenerating edit options…"
                )
                session.touch()
                store.save(session)
        session = _ensure_suggestion_partition(session, store)
        _ensure_outline_nodes(session)
        if _is_template_conversion_session(session):
            _ensure_template_section_keys(session)
        try:
            source_path = uploaded_document_path(session.run_id)
        except Exception:
            source_path = None
        if _enrich_preview_document_table_geometry(session, source_path=source_path):
            session.touch()
            store.save(session)
        else:
            session.touch()
            store.save(session)
        payload = session.to_user_dict()
        payload["navigation_groups"] = build_navigation_groups(
            session.section_map,
            set(session.selected_section_ids or []),
            selected_issues=list(session.selected_checklist_items or []),
            suggestions=list(session.llm_suggestions or []),
            issue_to_sections=dict(session.issue_to_sections or {}),
        )
        if include_blocks:
            payload["original_blocks"] = build_original_blocks(session)
        return payload

    @router.get("/session/{session_id}/sections")
    async def get_selected_sections(session_id: str):
        try:
            session = store.load(session_id)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        session = _ensure_suggestion_partition(session, store)
        selected = {section_id for section_id in session.selected_section_ids}
        return {
            "sections": [section for section in session.section_map if section["section_id"] in selected],
            "suggestions": session.llm_suggestions,
            "validated_suggestions": session.llm_suggestions,
        }

    @router.get("/session/{session_id}/preview")
    async def get_preview(
        session_id: str,
        background_tasks: BackgroundTasks,
        regenerate_pdf: bool = Query(False, description="Queue DOCX→PDF conversion in the background."),
    ):
        try:
            session = store.load(session_id)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        preview_ready = False
        preview_html_error = None
        preview_pdf_ready = False
        preview_pdf_error = str((session.meta or {}).get("preview_pdf_error") or "").strip() or None
        preview_pdf_pending = bool((session.meta or {}).get("preview_pdf_refreshing"))
        refresh_started = float((session.meta or {}).get("preview_pdf_refresh_started", 0) or 0)
        if preview_pdf_pending and refresh_started and (time.time() - refresh_started) > 600:
            session.meta = dict(session.meta or {})
            session.meta["preview_pdf_refreshing"] = False
            preview_pdf_pending = False
            if not preview_pdf_error:
                preview_pdf_error = "PDF preview generation timed out. Retrying…"
        source_path = uploaded_document_path(session.run_id)
        source_is_pdf = source_path.suffix.lower() == ".pdf"
        accepted_count = len(session.accepted_changes or [])
        applied_count = int((session.meta or {}).get("preview_applied_count", 0) or 0)
        docx_path = _preview_docx_path(report_dir, session.run_id)
        needs_docx_sync = (not source_is_pdf) and (
            applied_count != accepted_count or not docx_path.is_file()
        )
        try:
            if needs_docx_sync:
                docx_path = _ensure_working_preview_docx(
                    session=session,
                    report_dir=report_dir,
                    uploaded_document_path=uploaded_document_path,
                    source_docx_for_apply=source_docx_for_apply,
                )
            # PDF review does not depend on the working DOCX preview.
            preview_ready = True if source_is_pdf else docx_path.is_file()
            preview_pdf_ready, cached_error = _cached_preview_pdf_ready(
                session,
                report_dir=report_dir,
                source_path=source_path,
            )
            if cached_error:
                preview_pdf_error = cached_error
            if not preview_pdf_ready and source_is_pdf and not (session.accepted_changes or []):
                preview_pdf_ready = source_path.is_file()
            if regenerate_pdf or (
                not preview_pdf_ready
                and not preview_pdf_pending
                and preview_ready
                and not (source_is_pdf and not (session.accepted_changes or []))
            ):
                # Never force a rebuild when a usable cached PDF already matches the working DOCX.
                if preview_pdf_ready and regenerate_pdf:
                    logger.info(
                        "Skipping regenerate_pdf for session %s — cached preview PDF is already ready",
                        session_id,
                    )
                elif _schedule_preview_pdf_refresh(session_id, background_tasks=background_tasks):
                    preview_pdf_pending = True
                    preview_pdf_error = None
            if needs_docx_sync:
                session.touch()
                store.save(session)
        except Exception as exc:
            logger.exception("Preview DOCX sync failed")
            preview_html_error = str(exc)

        source_pdf_ready = source_is_pdf and source_path.is_file()
        if not source_pdf_ready:
            source_cache = _source_pdf_cache_path(report_dir, session.run_id)
            source_pdf_ready = source_cache.is_file() and source_cache.stat().st_size > 1024
            if not source_pdf_ready and source_path.suffix.lower() == ".docx":
                background_tasks.add_task(_background_prewarm_source_pdf, session_id)

        return {
            "session_id": session.session_id,
            "preview_mode": "pdf" if preview_pdf_ready else ("pdf_pending" if preview_pdf_pending else "docx_html"),
            "preview_ready": preview_ready,
            "preview_html_url": f"/optimizer/rewrite/session/{session.session_id}/preview/html",
            "preview_html_error": preview_html_error,
            "source_is_pdf": source_is_pdf or source_pdf_ready,
            "source_pdf_url": f"/optimizer/rewrite/session/{session.session_id}/source/pdf",
            "source_pdf_ready": source_pdf_ready,
            "preview_pdf_url": f"/optimizer/rewrite/session/{session.session_id}/preview/pdf",
            "preview_docx_url": f"/optimizer/rewrite/session/{session.session_id}/preview/docx",
            "preview_pdf_ready": preview_pdf_ready,
            "preview_pdf_pending": preview_pdf_pending,
            "preview_pdf_error": (
                None
                if (
                    preview_pdf_error
                    and "LibreOffice" in str(preview_pdf_error)
                    and _is_template_conversion_session(session)
                    and docx_path.is_file()
                )
                else preview_pdf_error
            ),
            "preferred_preview": (
                "docx_html"
                if _is_template_conversion_session(session) and not preview_pdf_ready
                else "pdf"
            ),
            "preview_stale": bool((session.meta or {}).get("preview_stale")),
            "final_preview_ready": bool(
                (session.meta or {}).get("final_preview_ready")
                or (
                    _is_template_conversion_session(session)
                    and docx_path.is_file()
                )
            ),
            "preview_blocks": build_preview_blocks(session),
            "conversion_mode": (session.meta or {}).get("conversion_mode"),
            "template_aligned": bool((session.meta or {}).get("template_aligned")),
            "publication_template_path": (session.meta or {}).get("publication_template_path"),
            "publication_template_name": (session.meta or {}).get("publication_template_name"),
        }

    @router.get("/session/{session_id}/source/pdf")
    async def get_source_pdf(session_id: str, request: Request, background_tasks: BackgroundTasks):
        try:
            session = store.load(session_id)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        source_path = uploaded_document_path(session.run_id)
        inline = str(request.query_params.get("inline", "") or "").strip().lower() in {"1", "true", "yes", "on"}

        # Fast path: native PDF upload or already-cached conversion.
        if source_path.suffix.lower() == ".pdf" and source_path.is_file():
            pdf_path = source_path
        else:
            cache_path = _source_pdf_cache_path(report_dir, session.run_id)
            if (
                cache_path.is_file()
                and source_path.is_file()
                and cache_path.stat().st_mtime >= source_path.stat().st_mtime
                and cache_path.stat().st_size > 1024
            ):
                pdf_path = cache_path
            else:
                background_tasks.add_task(_background_prewarm_source_pdf, session_id)
                detail = "Source PDF is still being generated."
                if inline:
                    return HTMLResponse(
                        content=(
                            "<!doctype html><html><head><meta charset='utf-8'>"
                            "<title>Source PDF processing</title></head>"
                            f"<body>{detail}</body></html>"
                        ),
                        status_code=202,
                        media_type="text/html; charset=utf-8",
                    )
                return JSONResponse(status_code=202, content={"status": "processing", "detail": detail})

        return _file_download_response(
            pdf_path,
            media_type="application/pdf",
            filename=f"source-{session.run_id}.pdf",
            log_label=f"source-pdf-download session={session_id}",
            disposition="inline" if inline else "attachment",
        )

    def _editor_docx_candidates(session: RewriteSession, source_path: Path) -> list[Path]:
        docx_path = _preview_docx_path(report_dir, session.run_id)
        candidate_paths: list[Path] = []
        if source_path.suffix.lower() == ".docx":
            candidate_paths.append(Path(source_path))
        if docx_path.is_file():
            candidate_paths.append(docx_path)
        else:
            try:
                ensured = _ensure_working_preview_docx(
                    session=session,
                    report_dir=report_dir,
                    uploaded_document_path=uploaded_document_path,
                    source_docx_for_apply=source_docx_for_apply,
                )
                if ensured and Path(ensured).is_file():
                    candidate_paths.append(Path(ensured))
            except Exception:
                logger.exception("Could not ensure working preview DOCX for editor HTML")
        # Deduplicate while preserving order.
        seen: set[str] = set()
        unique: list[Path] = []
        for path in candidate_paths:
            key = str(path.resolve()) if path.exists() else str(path)
            if key in seen:
                continue
            seen.add(key)
            unique.append(path)
        return unique

    @router.get("/session/{session_id}/editor/document-html")
    async def get_editor_document_html(session_id: str, request: Request):
        """Full-document Word HTML for the middle-panel WYSIWYG editor."""
        try:
            session = store.load(session_id)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

        mount_prefix = _optimizer_mount_from_path(str(request.url.path))
        media_dir = report_dir / session.run_id / "preview_media"
        media_url_prefix = f"{mount_prefix}/rewrite/session/{session.session_id}/assets"
        source_path = uploaded_document_path(session.run_id)

        # Prefer native DOCX. PDF uploads stay on reconstructed section HTML.
        if source_path.suffix.lower() == ".pdf":
            return {
                "session_id": session_id,
                "html": "",
                "source": None,
                "has_word_html": False,
                "fallback_reason": "pdf_source",
            }

        html = ""
        used_path = None
        for candidate in _editor_docx_candidates(session, source_path):
            if not candidate.is_file() or candidate.suffix.lower() != ".docx":
                continue
            try:
                html = await asyncio.to_thread(
                    render_docx_editor_document_html,
                    candidate,
                    media_dir=media_dir,
                    media_url_prefix=media_url_prefix,
                )
                used_path = candidate
                if html.strip():
                    break
            except Exception:
                logger.exception("Editor document HTML render failed for %s", candidate)
                html = ""

        return {
            "session_id": session_id,
            "html": html,
            "source": str(used_path) if used_path else None,
            "has_word_html": bool(str(html or "").strip()),
        }

    @router.get("/session/{session_id}/section/{section_id}/editor-html")
    async def get_section_editor_html(session_id: str, section_id: str, request: Request):
        """Word-fidelity HTML for the selected section (editable middle panel)."""
        try:
            session = store.load(session_id)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        nodes = _ensure_outline_nodes(session)
        sid = str(section_id or "").strip()
        node = next((item for item in nodes if str(item.get("section_id") or "") == sid), None)
        if node is None:
            raise HTTPException(status_code=404, detail="Selected section was not found.")
        start_pid = str(node.get("paragraph_id") or "").strip()
        if not start_pid:
            raise HTTPException(status_code=404, detail="Section heading paragraph was not found.")
        current_level = int(node.get("level", 1) or 1)
        start_n = int(re.sub(r"^p-", "", start_pid, flags=re.I) or "0")
        end_candidates: list[tuple[int, str]] = []
        for other in nodes:
            if str(other.get("section_id") or "") == sid:
                continue
            if int(other.get("level", 1) or 1) > current_level:
                continue
            other_pid = str(other.get("paragraph_id") or "").strip()
            if not other_pid:
                continue
            other_n = int(re.sub(r"^p-", "", other_pid, flags=re.I) or "0")
            if other_n > start_n:
                end_candidates.append((other_n, other_pid))
        end_pid = min(end_candidates)[1] if end_candidates else ""

        mount_prefix = _optimizer_mount_from_path(str(request.url.path))
        media_dir = report_dir / session.run_id / "preview_media"
        media_url_prefix = f"{mount_prefix}/rewrite/session/{session.session_id}/assets"

        source_path = uploaded_document_path(session.run_id)
        # PDF→DOCX conversions lose layout fidelity; let the UI reconstruct from
        # CurrentDocumentState + table geometry instead of lossy preview DOCX.
        if source_path.suffix.lower() == ".pdf":
            return {
                "session_id": session_id,
                "section_id": sid,
                "heading": str(node.get("heading") or ""),
                "number": str(node.get("number") or ""),
                "start_paragraph_id": start_pid,
                "end_paragraph_id": end_pid or None,
                "html": "",
                "source": None,
                "has_word_html": False,
                "fallback_reason": "pdf_source",
            }

        html = ""
        used_path = None
        for candidate in _editor_docx_candidates(session, source_path):
            if not candidate.is_file() or candidate.suffix.lower() != ".docx":
                continue
            try:
                html = await asyncio.to_thread(
                    render_docx_section_range_html,
                    candidate,
                    start_paragraph_id=start_pid,
                    end_paragraph_id=end_pid or None,
                    include_heading=False,
                    media_dir=media_dir,
                    media_url_prefix=media_url_prefix,
                )
                used_path = candidate
                if html.strip():
                    break
            except Exception:
                logger.exception("Section editor HTML render failed for %s", candidate)
                html = ""

        return {
            "session_id": session_id,
            "section_id": sid,
            "heading": str(node.get("heading") or ""),
            "number": str(node.get("number") or ""),
            "start_paragraph_id": start_pid,
            "end_paragraph_id": end_pid or None,
            "html": html,
            "source": str(used_path) if used_path else None,
            "has_word_html": bool(str(html or "").strip()),
        }

    @router.get("/session/{session_id}/source/html")
    async def get_source_html(session_id: str, request: Request, embedded: bool = Query(True)):
        try:
            session = store.load(session_id)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        source_path = uploaded_document_path(session.run_id)
        if source_path.suffix.lower() == ".pdf":
            raise HTTPException(status_code=404, detail="Source HTML is not available for PDF uploads.")
        mount_prefix = _optimizer_mount_from_path(str(request.url.path))
        try:
            html = await asyncio.to_thread(
                _get_or_render_source_html,
                session,
                report_dir=report_dir,
                uploaded_document_path=uploaded_document_path,
                source_docx_for_apply=source_docx_for_apply,
                embedded=embedded,
                mount_prefix=mount_prefix,
            )
            if not html.strip():
                raise HTTPException(status_code=500, detail="Original DOCX preview rendered empty HTML.")
            return HTMLResponse(content=html, media_type="text/html; charset=utf-8")
        except HTTPException:
            raise
        except Exception as exc:
            logger.exception("Source DOCX HTML preview failed")
            raise HTTPException(status_code=500, detail=f"Could not render original DOCX preview: {exc}") from exc

    @router.get("/session/{session_id}/preview/html")
    async def get_preview_html(session_id: str, request: Request, embedded: bool = Query(False)):
        try:
            session = store.load(session_id)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        mount_prefix = _optimizer_mount_from_path(str(request.url.path))
        try:
            html = await asyncio.to_thread(
                _get_or_render_preview_html,
                session,
                report_dir=report_dir,
                uploaded_document_path=uploaded_document_path,
                source_docx_for_apply=source_docx_for_apply,
                embedded=embedded,
                mount_prefix=mount_prefix,
            )
            session.touch()
            store.save(session)
            if not html.strip():
                raise HTTPException(status_code=500, detail="DOCX preview rendered empty HTML.")
            logger.info(
                "Rendered DOCX HTML preview for session %s (%s bytes, embedded=%s)",
                session_id,
                len(html.encode("utf-8")),
                embedded,
            )
            return HTMLResponse(content=html, media_type="text/html; charset=utf-8")
        except HTTPException:
            raise
        except Exception as exc:
            logger.exception("DOCX HTML preview failed")
            raise HTTPException(status_code=500, detail=f"Could not render DOCX preview: {exc}") from exc

    @router.get("/session/{session_id}/preview/numbering/validate")
    async def validate_preview_numbering(session_id: str):
        """Compare OOXML numbering labels: upload → rewrite-preview → rendered HTML."""
        import re

        try:
            session = store.load(session_id)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

        source_path = uploaded_document_path(session.run_id)
        apply_source = source_docx_for_apply(source_path, session.run_id)
        preview_path = _ensure_working_preview_docx(
            session=session,
            report_dir=report_dir,
            uploaded_document_path=uploaded_document_path,
            source_docx_for_apply=source_docx_for_apply,
        )
        store.save(session)

        docx_mismatches = validate_numbering_against_source(apply_source, preview_path)
        html = render_docx_preview_html(
            preview_path,
            media_dir=_preview_media_dir(report_dir, session.run_id),
            media_url_prefix=f"/optimizer/rewrite/session/{session.session_id}/preview/media",
        )
        html_labels: dict[str, str] = {}
        for match in re.finditer(
            r'data-paragraph-id="(p-\d+)".*?<span class="number">([^<]+)</span>',
            html,
            flags=re.DOTALL,
        ):
            html_labels[match.group(1)] = match.group(2).strip()

        from docx import Document
        from rewrite_engine.docx_numbering import DocxNumberingResolver

        preview_doc = Document(str(preview_path))
        preview_labels = DocxNumberingResolver(preview_doc).labels_for_document(preview_doc)
        html_mismatches: list[dict[str, Any]] = []
        for paragraph_id, label, text in preview_labels:
            if not label:
                continue
            rendered = html_labels.get(paragraph_id, "")
            if rendered != label:
                html_mismatches.append(
                    {
                        "paragraph_id": paragraph_id,
                        "text": text[:120],
                        "expected": label,
                        "actual": rendered,
                    }
                )

        return {
            "session_id": session.session_id,
            "source_numpr": preview_numbering_is_corrupt(preview_path, apply_source) is False,
            "docx_mismatches": docx_mismatches,
            "html_mismatches": html_mismatches,
            "valid": not docx_mismatches and not html_mismatches,
        }

    @router.get("/session/{session_id}/preview/media/{filename}")
    async def get_preview_media(session_id: str, filename: str):
        try:
            session = store.load(session_id)
            run_id = session.run_id
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception:
            # Concurrent session writes can briefly fail JSON parse; fall back via listing.
            run_id = ""
            for payload in store.list_sessions():
                if str(payload.get("session_id") or "") == session_id:
                    run_id = str(payload.get("run_id") or "")
                    break
            if not run_id:
                raise HTTPException(status_code=404, detail="Rewrite session was not found.") from None
        media_dir = _preview_media_dir(report_dir, run_id).resolve()
        candidate = (media_dir / filename).resolve()
        if media_dir not in candidate.parents:
            raise HTTPException(status_code=400, detail="Invalid media path.")
        if not candidate.is_file():
            raise HTTPException(status_code=404, detail="Preview media not found.")
        return _cached_image_response(candidate, filename=filename)

    @router.get("/session/{session_id}/preview/pdf")
    async def get_preview_pdf(
        session_id: str,
        request: Request,
        background_tasks: BackgroundTasks,
        regenerate: bool = Query(False, description="Queue DOCX→PDF conversion in the background."),
    ):
        try:
            session = store.load(session_id)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

        source_path = uploaded_document_path(session.run_id)
        if regenerate:
            _schedule_preview_pdf_refresh(session_id, background_tasks=background_tasks)
        ready, error = _cached_preview_pdf_ready(
            session,
            report_dir=report_dir,
            source_path=source_path,
        )
        pdf_path = _preview_pdf_path(report_dir, session.run_id) if ready else None
        stored_error = str((session.meta or {}).get("preview_pdf_error") or "").strip() or None
        if not ready:
            if (
                source_path.suffix.lower() == ".pdf"
                and source_path.is_file()
                and not (session.accepted_changes or [])
            ):
                pdf_path = source_path
                error = None
            else:
                pdf_path = None
                error = stored_error or error or "PDF preview is still being generated. Try again shortly."
                if not (session.meta or {}).get("preview_pdf_refreshing"):
                    _schedule_preview_pdf_refresh(session_id, background_tasks=background_tasks)
        inline = str(request.query_params.get("inline", "") or "").strip().lower() in {"1", "true", "yes", "on"}
        if error or not pdf_path or not pdf_path.is_file():
            logger.warning("PDF preview unavailable for session %s: %s", session_id, error)
            pending = bool((session.meta or {}).get("preview_pdf_refreshing"))
            still_generating = pending or (
                not stored_error and "still being generated" in str(error or "").lower()
            )
            if inline:
                if still_generating:
                    return HTMLResponse(
                        content=(
                            "<!doctype html><html><head><meta charset='utf-8'>"
                            "<title>PDF preview processing</title></head>"
                            "<body>PDF preview is still being generated.</body></html>"
                        ),
                        status_code=202,
                        media_type="text/html; charset=utf-8",
                    )
                message = str(error or "PDF preview unavailable.")
                return HTMLResponse(
                    content=(
                        "<!doctype html><html><head><meta charset='utf-8'>"
                        "<style>body{font-family:Segoe UI,sans-serif;background:#2b2f36;color:#f8fafc;"
                        "display:flex;align-items:center;justify-content:center;height:100vh;margin:0;padding:24px;"
                        "text-align:center}</style></head><body>"
                        f"<p>{message}</p></body></html>"
                    ),
                    status_code=503,
                    media_type="text/html; charset=utf-8",
                )
            if still_generating:
                return JSONResponse(
                    status_code=202,
                    content={
                        "status": "processing",
                        "detail": error or "PDF preview is still being generated.",
                    },
                )
            raise HTTPException(status_code=503, detail=error or "PDF preview unavailable.")
        assert pdf_path is not None
        return _file_download_response(
            pdf_path,
            media_type="application/pdf",
            filename=f"rewrite-preview-{session.run_id}.pdf",
            log_label="preview-pdf-download",
            disposition="inline" if inline else "attachment",
        )

    @router.get("/session/{session_id}/preview/docx")
    async def get_preview_docx(
        session_id: str,
        generated_only: bool = Query(
            False,
            description="Serve the already-generated final DOCX without rebuilding.",
        ),
    ):
        try:
            session = store.load(session_id)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        logger.info("DOCX download requested for session %s (run_id=%s)", session_id, session.run_id)
        docx_path = _preview_docx_path(report_dir, session.run_id)
        final_ready = bool((session.meta or {}).get("final_preview_ready"))
        if generated_only or final_ready:
            if not docx_path.is_file():
                raise HTTPException(
                    status_code=409,
                    detail="Preview has not been generated yet. Click Generate first.",
                )
            return _file_download_response(
                docx_path,
                media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                filename=f"rewrite-preview-{session.run_id}.docx",
                log_label=f"preview-docx-download session={session_id} generated_only=1",
            )
        docx_path = _ensure_working_preview_docx(
            session=session,
            report_dir=report_dir,
            uploaded_document_path=uploaded_document_path,
            source_docx_for_apply=source_docx_for_apply,
        )
        store.save(session)
        return _file_download_response(
            docx_path,
            media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            filename=f"rewrite-preview-{session.run_id}.docx",
            log_label=f"preview-docx-download session={session_id}",
        )

    @router.post("/session/{session_id}/preview/generate")
    async def generate_final_preview(session_id: str, background_tasks: BackgroundTasks):
        """Rebuild Preview + downloadable DOCX from CurrentDocumentState (preview_document).

        Never reuses the uploaded source PDF as the Final Preview. Always serializes
        the latest editable state, then renders Preview from that FinalDocumentModel.
        """
        try:
            session = store.load(session_id)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

        source_path = uploaded_document_path(session.run_id)
        source_is_pdf = source_path.suffix.lower() == ".pdf"
        session.meta = dict(session.meta or {})
        digest_before = _preview_document_state_digest(session)
        logger.info(
            "generate_before session_id=%s hash=%s paragraph_count=%s modified_sections=%s "
            "modified_paragraphs=%s accepted_count=%s manual_sections=%s",
            session_id,
            digest_before.get("hash"),
            digest_before.get("paragraph_count"),
            digest_before.get("modified_section_count"),
            (digest_before.get("modified_paragraph_ids") or [])[:40],
            digest_before.get("accepted_count"),
            digest_before.get("manual_edit_sections"),
        )

        session.meta["final_preview_ready"] = False
        session.meta["preview_stale"] = True
        session.meta.pop("preview_pdf_error", None)
        _invalidate_preview_pdf_cache(report_dir, session.run_id)

        html_cache = _preview_html_cache_path(report_dir, session.run_id)
        with contextlib.suppress(Exception):
            if html_cache.is_file():
                html_cache.unlink()

        t0 = time.perf_counter()
        preview_docx = _preview_docx_path(report_dir, session.run_id)
        try:
            # Single source of truth: preview_document (manual edits + accepted AI + structure).
            # Uses publication template styles when conversion uploaded a .docx template.
            _export_session_preview_docx(session, preview_docx)
            session.meta["preview_docx_path"] = str(preview_docx.resolve())
            session.meta["preview_applied_count"] = len(session.accepted_changes or [])
            session.meta["final_docx_source"] = "preview_document"
            if _session_publication_template_path(session):
                session.meta["final_docx_source"] = "template_styled_preview_document"
            logger.info(
                "generate_serialized session_id=%s replaced_paragraph_ids=%s final_docx=%s",
                session_id,
                (digest_before.get("modified_paragraph_ids") or [])[:40],
                preview_docx,
            )

            pdf_path, error = _render_final_pdf_from_preview_docx(
                session=session,
                report_dir=report_dir,
                preview_docx=preview_docx,
            )
        except Exception as exc:
            logger.exception("preview_generate failed session_id=%s", session_id)
            session.meta["preview_pdf_error"] = str(exc)
            session.meta["final_preview_ready"] = False
            session.touch()
            store.save(session)
            raise HTTPException(status_code=500, detail=f"Could not generate preview: {exc}") from exc

        digest_after = _preview_document_state_digest(session)
        docx_ready = preview_docx.is_file()
        pdf_ready = bool(pdf_path and Path(pdf_path).is_file())
        # DOCX HTML preview is the primary viewer — PDF conversion is optional
        # (LibreOffice / Word). Never block Generate when the DOCX is ready.
        version = f"{digest_after['hash'][:12]}-{int(time.time())}"
        session.meta["preview_pdf_refreshing"] = False
        session.meta["final_preview_ready"] = docx_ready
        session.meta["preview_stale"] = not docx_ready
        session.meta["final_preview_generated_at"] = time.time()
        session.meta["final_document_hash"] = str(digest_after.get("hash") or "")
        session.meta["final_preview_version"] = version
        session.meta["preview_pdf_pipeline"] = "preview_document_generate"
        session.meta["preview_pdf_token"] = int(str(digest_after.get("hash") or "0")[:8], 16)
        session.meta["preview_render_source"] = "final_document_model"
        if pdf_ready:
            session.meta.pop("preview_pdf_error", None)
        elif error and "LibreOffice" in str(error):
            # Soft note only — Preview pane uses DOCX HTML without a converter.
            session.meta.pop("preview_pdf_error", None)
            session.meta["preview_pdf_optional"] = str(error)
        elif error:
            session.meta["preview_pdf_error"] = error
        session.touch()
        store.save(session)

        logger.info(
            "generate_after session_id=%s hash=%s version=%s pdf_ready=%s docx_ready=%s pdf_path=%s "
            "render_source=final_document_model generate_ms=%.1f",
            session_id,
            digest_after.get("hash"),
            version,
            pdf_ready,
            docx_ready,
            pdf_path,
            (time.perf_counter() - t0) * 1000.0,
        )

        return {
            "session_id": session.session_id,
            "generated": True,
            "source_is_pdf": source_is_pdf,
            "preview_pdf_ready": pdf_ready,
            "preview_pdf_pending": False,
            "preview_stale": not docx_ready,
            "final_preview_ready": docx_ready,
            "final_document_hash": digest_after.get("hash"),
            "final_preview_version": version,
            "document_state_before": digest_before,
            "document_state_after": digest_after,
            "preview_render_source": "final_document_model",
            "preview_pdf_url": (
                f"/optimizer/rewrite/session/{session.session_id}/preview/pdf"
                f"?v={version}"
            ),
            "preview_docx_url": (
                f"/optimizer/rewrite/session/{session.session_id}/preview/docx"
                f"?generated_only=1&v={version}"
            ),
            "preview_html_url": (
                f"/optimizer/rewrite/session/{session.session_id}/preview/html"
                f"?v={version}"
            ),
            "preview_blocks": build_preview_blocks(session),
            "generate_ms": (time.perf_counter() - t0) * 1000.0,
            "preview_pdf_error": (session.meta or {}).get("preview_pdf_error"),
        }

    @router.post("/session/{session_id}/structure")
    async def update_structure(
        session_id: str,
        request: RewriteStructureRequest,
        background_tasks: BackgroundTasks,
    ):
        try:
            session = store.load(session_id)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        action = str(request.action or "").strip().lower()
        nodes = _ensure_outline_nodes(session)
        requested_section_id = str(
            request.section_id or (session.meta or {}).get("selected_section_id") or (nodes[0].get("section_id") if nodes else "")
        ).strip()
        node_index = next(
            (idx for idx, item in enumerate(nodes) if str(item.get("section_id") or "").strip() == requested_section_id),
            -1,
        )
        active_id = requested_section_id

        def structure_diagnostics() -> dict[str, Any]:
            hierarchy = [
                {
                    "section_id": str(item.get("section_id") or ""),
                    "number": str(item.get("number") or ""),
                    "heading": str(item.get("heading") or ""),
                    "parent_id": str(item.get("parent_id") or ""),
                    "level": int(item.get("level") or 1),
                }
                for item in nodes
            ]
            return {
                "message": "Selected section was not found.",
                "requested_section_id": requested_section_id,
                "session_id": session_id,
                "available_section_ids": [str(item.get("section_id") or "") for item in nodes],
                "document_hierarchy": hierarchy,
            }

        if action == "undo":
            if not _pop_outline_undo(session):
                return {
                    "session_id": session_id,
                    "outline_nodes": list((session.meta or {}).get("outline_nodes") or []),
                    "active_outline_id": active_id,
                    "selected_section_id": str((session.meta or {}).get("selected_section_id") or ""),
                    "section_map": list(session.section_map or []),
                    "selected_section_ids": list(session.selected_section_ids or []),
                    "preview_pdf_pending": bool((session.meta or {}).get("preview_pdf_refreshing")),
                    "preview_pdf_url": f"/optimizer/rewrite/session/{session_id}/preview/pdf",
                    "preview_docx_url": f"/optimizer/rewrite/session/{session_id}/preview/docx",
                }
            nodes = _ensure_outline_nodes(session)
            active_id = str((session.meta or {}).get("selected_section_id") or (nodes[0].get("section_id") if nodes else "") or "")
        else:
            if node_index < 0:
                logger.warning(
                    "draft_action_resolve_failed session_id=%s requested_section_id=%s action=%s",
                    session_id,
                    requested_section_id,
                    action,
                )
                raise HTTPException(status_code=404, detail=structure_diagnostics())
            _push_outline_undo(session)
            target = nodes[node_index]
            logger.info(
                "draft_action_start session_id=%s section_id=%s heading=%s number=%s action=%s",
                session_id,
                target.get("section_id"),
                target.get("heading"),
                target.get("number"),
                action,
            )
            paragraphs = list((session.ensure_preview().get("paragraphs") or []))

            if action == "rename":
                heading = str(request.heading or "").strip()
                if not heading:
                    raise HTTPException(status_code=400, detail="Heading is required for rename.")
                target["heading"] = heading
                active_id = str(target.get("section_id") or "")
            elif action in {"insert_above", "insert_below", "add_subsection"}:
                requested_heading = _sanitize_outline_heading(str(request.heading or "").strip()) or "New Section"
                if action == "insert_above":
                    parent_id = str(target.get("parent_id") or "") or None
                    level = int(target.get("level", 1) or 1)
                    insert_at = node_index
                    para_insert = _paragraph_insert_index_for_node(nodes, paragraphs, node_index, place="above")
                elif action == "insert_below":
                    parent_id = str(target.get("parent_id") or "") or None
                    level = int(target.get("level", 1) or 1)
                    _, subtree_end = _outline_subtree_range(nodes, node_index)
                    insert_at = subtree_end + 1
                    para_insert = _paragraph_insert_index_for_node(nodes, paragraphs, node_index, place="below")
                else:
                    parent_id = str(target.get("section_id") or "")
                    level = int(target.get("level", 1) or 1) + 1
                    _, subtree_end = _outline_subtree_range(nodes, node_index)
                    insert_at = subtree_end + 1
                    para_insert = _paragraph_insert_index_for_node(nodes, paragraphs, node_index, place="below")
                new_node = _new_outline_node(
                    session,
                    parent_id=parent_id,
                    level=level,
                )
                new_node["heading"] = requested_heading
                nodes.insert(insert_at, new_node)
                _insert_authored_section_content(
                    session,
                    node=new_node,
                    index=para_insert,
                    content_blocks=list(request.content_blocks or []),
                    report_dir=report_dir,
                )
                active_id = str(new_node.get("section_id") or "")
            elif action == "delete":
                start, end = _outline_subtree_range(nodes, node_index)
                _remove_section_paragraph_block(session, nodes, start, end)
                del nodes[start : end + 1]
                if not nodes:
                    nodes = _build_outline_nodes_from_preview(session)
                next_index = min(start, len(nodes) - 1)
                active_id = str(nodes[next_index].get("section_id") or "")
            elif action in {"move_up", "move_down"}:
                start, end = _outline_subtree_range(nodes, node_index)
                block = nodes[start : end + 1]
                parent_id = str(target.get("parent_id") or "") or None
                sibling_starts: list[int] = []
                pos = 0
                while pos < len(nodes):
                    node = nodes[pos]
                    node_parent = str(node.get("parent_id") or "") or None
                    if node_parent == parent_id:
                        sibling_starts.append(pos)
                    _, block_end = _outline_subtree_range(nodes, pos)
                    pos = block_end + 1
                current_sibling_idx = next((idx for idx, value in enumerate(sibling_starts) if value == start), -1)
                if current_sibling_idx >= 0:
                    if action == "move_up" and current_sibling_idx > 0:
                        prev_start = sibling_starts[current_sibling_idx - 1]
                        _, _prev_end = _outline_subtree_range(nodes, prev_start)
                        reordered = nodes[:prev_start] + block + nodes[prev_start:start] + nodes[end + 1 :]
                        nodes = reordered
                    elif action == "move_down" and current_sibling_idx < len(sibling_starts) - 1:
                        next_start = sibling_starts[current_sibling_idx + 1]
                        _, next_end = _outline_subtree_range(nodes, next_start)
                        reordered = nodes[:start] + nodes[end + 1 : next_end + 1] + block + nodes[next_end + 1 :]
                        nodes = reordered
                active_id = str(target.get("section_id") or "")
            else:
                raise HTTPException(status_code=400, detail="Unsupported structure action.")

        nodes = _renumber_outline_nodes(nodes)
        _sync_outline_headings_to_preview(session, nodes)
        _rebuild_section_map_from_outline(session, nodes)
        session.meta = dict(session.meta or {})
        session.meta["outline_structure_edited"] = True
        session.meta["outline_nodes"] = copy.deepcopy(nodes)
        session.meta["outline_active_id"] = active_id
        session.meta["selected_section_id"] = active_id
        session.selected_section_id = active_id

        # Persist working DOCX directly from the central preview model.
        preview_docx = _preview_docx_path(report_dir, session.run_id)
        _export_session_preview_docx(session, preview_docx)
        session.meta["preview_docx_path"] = str(preview_docx.resolve())
        session.meta["preview_applied_count"] = len(session.accepted_changes or [])
        session.meta["final_preview_ready"] = False
        session.meta["preview_stale"] = True

        # Preview panel rebuilds only when the user clicks Generate.
        _invalidate_preview_pdf_cache(report_dir, session.run_id)
        session.meta["preview_pdf_refreshing"] = False
        session.meta.pop("preview_pdf_error", None)
        preview_pdf_pending = False

        session.touch()
        store.save(session)
        resolved = next((item for item in nodes if str(item.get("section_id") or "") == active_id), None)
        logger.info(
            "draft_action_result session_id=%s section_id=%s heading=%s number=%s action=%s result=ok",
            session_id,
            active_id,
            (resolved or {}).get("heading"),
            (resolved or {}).get("number"),
            action,
        )
        return {
            "session_id": session_id,
            "outline_nodes": list((session.meta or {}).get("outline_nodes") or []),
            "active_outline_id": active_id,
            "selected_section_id": active_id,
            "section_map": list(session.section_map or []),
            "selected_section_ids": list(session.selected_section_ids or []),
            "preview_document": copy.deepcopy(session.ensure_preview()),
            "preview_blocks": build_preview_blocks(session),
            "preview_pdf_url": f"/optimizer/rewrite/session/{session.session_id}/preview/pdf",
            "preview_docx_url": f"/optimizer/rewrite/session/{session.session_id}/preview/docx",
            "preview_pdf_ready": False,
            "preview_pdf_pending": False,
            "preview_stale": True,
            "final_preview_ready": False,
        }

    @router.post("/session/{session_id}/structure/select")
    async def select_structure_section(session_id: str, request: RewriteStructureSelectRequest):
        try:
            session = store.load(session_id)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        nodes = _ensure_outline_nodes(session)
        requested_section_id = str(request.section_id or "").strip()
        selected = next((item for item in nodes if str(item.get("section_id") or "") == requested_section_id), None)
        if selected is None:
            logger.warning(
                "draft_select_resolve_failed session_id=%s requested_section_id=%s",
                session_id,
                requested_section_id,
            )
            raise HTTPException(
                status_code=404,
                detail={
                    "message": "Selected section was not found.",
                    "requested_section_id": requested_section_id,
                    "session_id": session_id,
                    "available_section_ids": [str(item.get("section_id") or "") for item in nodes],
                    "document_hierarchy": [
                        {
                            "section_id": str(item.get("section_id") or ""),
                            "number": str(item.get("number") or ""),
                            "heading": str(item.get("heading") or ""),
                            "parent_id": str(item.get("parent_id") or ""),
                            "level": int(item.get("level") or 1),
                        }
                        for item in nodes
                    ],
                },
            )
        session.meta = dict(session.meta or {})
        session.meta["selected_section_id"] = requested_section_id
        session.meta["outline_active_id"] = requested_section_id
        session.selected_section_id = requested_section_id
        session.touch()
        store.save(session)
        logger.info(
            "draft_select session_id=%s section_id=%s heading=%s number=%s",
            session_id,
            requested_section_id,
            selected.get("heading"),
            selected.get("number"),
        )
        return {
            "session_id": session_id,
            "selected_section_id": requested_section_id,
            "selected_heading": str(selected.get("heading") or ""),
            "selected_number": str(selected.get("number") or ""),
        }

    def _analysis_response_payload(
        *,
        session_id: str,
        section_id: str,
        node: dict[str, Any],
        heading: str,
        cached_or_live: dict[str, Any],
        cache_hit: bool,
    ) -> dict[str, Any]:
        suggestions = list(
            cached_or_live.get("suggested_actions")
            or cached_or_live.get("recommendations")
            or []
        )
        pending = [
            item
            for item in suggestions
            if isinstance(item, dict) and str(item.get("status") or "pending").lower() == "pending"
        ]
        scores = {
            "readability_score": int(cached_or_live.get("readability_score") or 0),
            "compliance_score": int(cached_or_live.get("compliance_score") or 0),
            "grammar_score": int(cached_or_live.get("grammar_score") or 0),
        }
        return {
            "session_id": session_id,
            "section_id": section_id,
            "document_type": str(cached_or_live.get("document_type") or "Unknown"),
            "section_number": str(node.get("number") or cached_or_live.get("section_number") or ""),
            "section_heading": str(cached_or_live.get("section_heading") or heading),
            "heading": str(cached_or_live.get("section_heading") or heading),
            "readability_score": scores["readability_score"],
            "compliance_score": scores["compliance_score"],
            "grammar_score": scores["grammar_score"],
            "detected_issues": list(cached_or_live.get("detected_issues") or []),
            "suggested_actions": pending,
            "recommendations": pending,
            "confidence": int(cached_or_live.get("confidence") or 80),
            "cache_hit": cache_hit,
            "analyzing": False,
            "llm_used": bool(cached_or_live.get("llm_used")),
            "llm_error": str(cached_or_live.get("llm_error") or ""),
            "message": (
                str(cached_or_live.get("message") or "")
                or (
                    "No AI improvements are recommended for this section."
                    if not pending
                    else ""
                )
            ),
        }

    @router.post("/session/{session_id}/section/enhance")
    async def enhance_section(session_id: str, request: RewriteSectionEnhanceRequest):
        try:
            session = store.load(session_id)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        nodes = _ensure_outline_nodes(session)
        section_id = str(request.section_id or "").strip()
        node = next((item for item in nodes if str(item.get("section_id") or "") == section_id), None)
        if node is None:
            raise HTTPException(status_code=404, detail="Selected section was not found.")
        user_instruction = str(request.user_instruction or "").strip()
        if not user_instruction:
            raise HTTPException(
                status_code=400,
                detail="Describe how this section should be improved before running Enhance.",
            )
        heading = str(request.draft_heading or node.get("heading") or "Untitled Section").strip()
        draft_blocks = list(request.draft_content_blocks or [])
        if draft_blocks:
            section_text = "\n".join(
                _content_text_from_block(item) for item in draft_blocks if isinstance(item, dict)
            ).strip()
        else:
            section_blocks = [
                paragraph
                for paragraph in (session.ensure_preview().get("paragraphs") or [])
                if str(paragraph.get("section_id") or "") == section_id
            ]
            section_text = "\n".join(
                str(item.get("text") or "")
                for item in section_blocks
                if str(item.get("text") or "").strip() and not item.get("is_heading")
            ).strip()
            if not section_text:
                section_text = "\n".join(
                    str(item.get("text") or "") for item in section_blocks if str(item.get("text") or "").strip()
                ).strip()
        if not section_text:
            raise HTTPException(status_code=400, detail="Selected section has no content to enhance.")

        if _is_template_conversion_session(session):
            template_keys = {
                str(item or "").strip().lower()
                for item in _ensure_template_section_keys(session)
                if str(item or "").strip()
            }
            heading_key = re.sub(r"\s+", " ", heading.lower()).strip()
            heading_key = re.sub(r"^\d+(?:\.\d+)*\.?\s*", "", heading_key).rstrip(":").strip()
            heading_key = heading_key.replace("&", " and ")
            heading_key = re.sub(r"\s+", " ", heading_key).strip()
            if template_keys and heading_key and heading_key not in template_keys:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        "This section is not in the publication template. "
                        "Only matched template sections can be rewritten."
                    ),
                )

        try:
            llm_config = require_server_llm_config()
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"LLM is not configured: {exc}") from exc

        messages = [
            {
                "role": "system",
                "content": (
                    "You edit document sections for publication-quality manuscripts. "
                    "Follow the user's instruction exactly — any free-form request is allowed "
                    "(summarize, expand, merge paragraphs, rewrite as bullet points, convert to a table, "
                    "add a table, split content, change tone, fix grammar, restructure, etc.). "
                    "Do not limit yourself to a fixed action list. "
                    "Preserve factual meaning unless the instruction explicitly asks to remove content. "
                    "Return ONLY the updated section body. "
                    "Use plain text with blank lines between paragraphs. "
                    "For bullet lists, start each item with '- '. "
                    "For numbered lists, start each item with '1. ', '2. ', etc. "
                    "For tables, return GitHub-style markdown pipes, for example:\n"
                    "| Column A | Column B |\n"
                    "| --- | --- |\n"
                    "| value | value |\n"
                    "Do not return JSON, markdown fences, explanations, labels, or before/after comparisons."
                ),
            },
            {
                "role": "user",
                "content": (
                    f"Section heading: {heading}\n\n"
                    f"Current section content:\n{section_text[:16000]}\n\n"
                    f"Instruction:\n{user_instruction}"
                ),
            },
        ]
        # When converting toward a publication template, give the LLM the target outline.
        template_names = [
            str(item.get("heading") or "").strip()
            for item in list((session.meta or {}).get("template_gap_sections") or [])
            if str(item.get("heading") or "").strip()
        ]
        outline_titles = [
            str(item.get("heading") or "").strip()
            for item in nodes
            if str(item.get("heading") or "").strip()
            and not item.get("template_only")
        ]
        if str((session.meta or {}).get("conversion_mode") or "") == "manuscript_to_publication":
            messages[1]["content"] += (
                "\n\nPublication-template conversion context:\n"
                f"- Manuscript outline headings: {', '.join(outline_titles[:40]) or 'n/a'}\n"
                f"- Template-only sections still missing content: {', '.join(template_names[:40]) or 'none'}\n"
                "Align the rewrite with publication structure when the instruction asks for it."
            )
        try:
            result = await generate_text_response(
                messages,
                llm_config,
                max_completion_tokens=3500,
                timeout_seconds=120,
            )
            content_text = _clean_section_enhance_output(str(result.get("text") or ""))
        except Exception as exc:
            logger.exception("Section enhance failed for session=%s section=%s", session_id, section_id)
            detail = str(exc)
            if "getaddrinfo failed" in detail.lower() or "name or service not known" in detail.lower():
                detail = (
                    "Could not reach the Azure OpenAI endpoint (DNS lookup failed). "
                    "Check AZURE_OPENAI_ENDPOINT in .env is a real resource URL, then restart the server."
                )
            raise HTTPException(status_code=502, detail=f"AI Enhance failed: {detail}") from exc
        if not content_text or content_text == "NO_CHANGE":
            raise HTTPException(
                status_code=502,
                detail="AI Enhance returned no updated content. Try a more specific instruction.",
            )
        return {
            "session_id": session_id,
            "section_id": section_id,
            "content_text": content_text,
        }

    @router.post("/session/{session_id}/section/analyze")
    async def analyze_section(session_id: str, request: RewriteSectionAnalyzeRequest):
        try:
            session = store.load(session_id)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        nodes = _ensure_outline_nodes(session)
        section_id = str(request.section_id or "").strip()
        node = next((item for item in nodes if str(item.get("section_id") or "") == section_id), None)
        if node is None:
            raise HTTPException(status_code=404, detail="Selected section was not found.")
        section_blocks = [
            paragraph
            for paragraph in (session.ensure_preview().get("paragraphs") or [])
            if str(paragraph.get("section_id") or "") == section_id
        ]
        heading = str(request.draft_heading or node.get("heading") or "Untitled Section").strip()
        user_instruction = str(request.user_instruction or "").strip()
        if not user_instruction:
            raise HTTPException(
                status_code=400,
                detail="Describe how this section should be improved before running Enhance.",
            )
        draft_blocks = list(request.draft_content_blocks or [])
        if draft_blocks:
            section_text = "\n".join(
                _content_text_from_block(item) for item in draft_blocks if isinstance(item, dict)
            ).strip()
            content_hash = hashlib.sha1(
                f"{section_id}\n{heading}\n{user_instruction}\n{json.dumps(draft_blocks, ensure_ascii=False, sort_keys=True)}".encode(
                    "utf-8"
                )
            ).hexdigest()
        else:
            section_text = "\n".join(
                str(item.get("text") or "")
                for item in section_blocks
                if str(item.get("text") or "").strip() and not item.get("is_heading")
            )
            if not section_text:
                section_text = "\n".join(
                    str(item.get("text") or "") for item in section_blocks if str(item.get("text") or "").strip()
                )
            content_hash = hashlib.sha1(
                f"{_section_content_hash(section_id, heading, section_blocks)}\n{user_instruction}".encode("utf-8")
            ).hexdigest()
        session.meta = dict(session.meta or {})
        analysis_cache = dict(session.meta.get("ai_section_analysis_cache") or {})
        cached = analysis_cache.get(section_id) if not request.force else None
        if cached and str(cached.get("content_hash") or "") == content_hash:
            # Upgrade legacy cache entries that only have operation/reason pairs.
            legacy_recs = list(cached.get("suggested_actions") or cached.get("recommendations") or [])
            needs_upgrade = any(
                isinstance(item, dict) and not str(item.get("before") or "").strip() for item in legacy_recs
            ) or (legacy_recs and not isinstance(legacy_recs[0], dict))
            # Retry when prior attempt never reached the LLM (config/network/parse failure).
            should_retry_llm = (not bool(cached.get("llm_used"))) and not bool(cached.get("llm_skip_retry"))
            if not needs_upgrade and not should_retry_llm:
                return _analysis_response_payload(
                    session_id=session_id,
                    section_id=section_id,
                    node=node,
                    heading=heading,
                    cached_or_live=cached,
                    cache_hit=True,
                )

        neighbor_context = _section_neighbor_context(session, nodes, section_id)
        document_type = _infer_document_type(session, section_text)
        scores = _heuristic_section_scores(section_text)
        suggested_actions = _fallback_section_suggestions(section_id, section_text, heading)
        confidence = 82
        llm_used = False
        llm_error = ""
        detected_issues: list[str] = []

        llm_config, llm_config_error = _soft_llm_config(require_server_llm_config)
        if not llm_config:
            llm_error = llm_config_error or "LLM is not configured."
            detected_issues = _detected_issues_from_suggestions(suggested_actions)
            logger.warning(
                "section_analysis_llm_unavailable session=%s section=%s reason=%s",
                session_id,
                section_id,
                llm_error,
            )
        else:
            try:
                # Keep enough room for multiple before/after suggestion cards.
                completion_budget = 3500
                section_payload = section_text[:16000]
                payload = {
                    "document_type_hint": document_type,
                    "section_number": str(node.get("number") or ""),
                    "section_heading": heading,
                    "section_content": section_payload,
                    "user_instruction": user_instruction,
                    "previous_heading": neighbor_context["previous_heading"],
                    "previous_content": neighbor_context["previous_content"],
                    "next_heading": neighbor_context["next_heading"],
                    "next_content": neighbor_context["next_content"],
                    "supported_suggestion_types": list(SECTION_AI_SUGGESTION_TYPES),
                    "document_metadata": {
                        "run_id": session.run_id,
                        "filename": session.filename,
                    },
                    "user_manual_changes": (
                        (session.meta.get("manual_edit_log") or {}).get(section_id) or {}
                    ),
                    "output_contract": {
                        "suggested_actions_item_keys": [
                            "title",
                            "explanation",
                            "before",
                            "after",
                            "confidence",
                        ],
                        "max_suggestions": 8,
                    },
                }
                messages = [
                    {
                        "role": "system",
                        "content": (
                            "You are an expert GxP / regulated-document quality analyst. "
                            "The user will provide an explicit instruction describing the edits they want. "
                            "Only generate suggested_actions that directly fulfill that user_instruction. "
                            "Do not invent unrelated improvements. "
                            "Analyze the selected section with surrounding context and return JSON only with keys: "
                            "document_type, section_number, section_heading, readability_score, compliance_score, "
                            "grammar_score, detected_issues, suggested_actions, confidence. "
                            "Scores must be integers 0-100. "
                            "suggested_actions must be an array of objects with keys: "
                            "title, explanation, before, after, confidence. "
                            "title must be one of the supported_suggestion_types. "
                            "before must be exact text copied from the section (or heading for Heading Improvement). "
                            "after must be the improved replacement text and must differ from before. "
                            "Prefer 1-6 high-value actionable suggestions that match the user_instruction. "
                            "Return an empty suggested_actions array only when the instruction cannot be applied. "
                            "Do not invent regulatory facts that are not supported by the section."
                        ),
                    },
                    {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
                ]
                logger.info(
                    "section_analysis_llm_request session=%s section=%s chars=%s tokens=%s model=%s",
                    session_id,
                    section_id,
                    len(section_payload),
                    completion_budget,
                    str(llm_config.get("display_model") or llm_config.get("model") or ""),
                )
                llm_result = await generate_text_response(
                    messages,
                    llm_config,
                    max_completion_tokens=completion_budget,
                    timeout_seconds=120,
                )
                raw_text = str(llm_result.get("text") or "").strip()
                if not raw_text:
                    raise LLMReviewError("LLM returned empty content for section analysis.")
                parsed = _parse_llm_json_object(raw_text)
                llm_used = True
                candidate_type = str(parsed.get("document_type") or "").strip()
                if candidate_type:
                    document_type = candidate_type
                for key in ("readability_score", "compliance_score", "grammar_score"):
                    try:
                        scores[key] = max(0, min(100, int(parsed.get(key, scores[key]))))
                    except (TypeError, ValueError):
                        pass
                raw_actions = parsed.get("suggested_actions")
                if raw_actions is None:
                    raw_actions = parsed.get("recommendations")
                if isinstance(raw_actions, list):
                    normalized = _normalize_section_suggestions(
                        raw_actions, section_id=section_id, section_text=section_text
                    )
                    suggested_actions = normalized
                    if raw_actions and not normalized:
                        llm_error = (
                            "LLM returned suggestions but none included usable before/after text."
                        )
                        logger.warning(
                            "section_analysis_llm_unusable_actions session=%s section=%s raw_count=%s",
                            session_id,
                            section_id,
                            len(raw_actions),
                        )
                        suggested_actions = _fallback_section_suggestions(
                            section_id, section_text, heading
                        )
                detected = parsed.get("detected_issues")
                if isinstance(detected, list):
                    detected_issues = [str(item).strip() for item in detected if str(item).strip()]
                else:
                    detected_issues = _detected_issues_from_suggestions(suggested_actions)
                try:
                    confidence = int(parsed.get("confidence") or (90 if suggested_actions else 75))
                except (TypeError, ValueError):
                    confidence = 90 if suggested_actions else 75
                logger.info(
                    "section_analysis_llm_ok session=%s section=%s suggestions=%s",
                    session_id,
                    section_id,
                    len(suggested_actions),
                )
            except (LLMReviewError, json.JSONDecodeError, ValueError) as exc:
                llm_error = str(exc) or "LLM section analysis failed."
                detected_issues = _detected_issues_from_suggestions(suggested_actions)
                logger.warning(
                    "section_analysis_llm_fallback session=%s section=%s error=%s",
                    session_id,
                    section_id,
                    llm_error,
                    exc_info=True,
                )
            except Exception as exc:
                llm_error = str(exc) or "Unexpected LLM failure during section analysis."
                detected_issues = _detected_issues_from_suggestions(suggested_actions)
                logger.warning(
                    "section_analysis_llm_failed session=%s section=%s error=%s",
                    session_id,
                    section_id,
                    llm_error,
                    exc_info=True,
                )

        if not detected_issues:
            detected_issues = _detected_issues_from_suggestions(suggested_actions)

        message = ""
        if not suggested_actions:
            message = "No AI improvements are recommended for this section."
        if llm_error and not llm_used:
            message = (
                f"AI Enhancement could not use the LLM ({llm_error}). "
                + (message if not suggested_actions else "Showing local heuristic suggestions.")
            ).strip()

        analysis_payload = {
            "content_hash": content_hash,
            "document_type": document_type,
            "section_number": str(node.get("number") or ""),
            "section_heading": heading,
            "readability_score": scores["readability_score"],
            "compliance_score": scores["compliance_score"],
            "grammar_score": scores["grammar_score"],
            "detected_issues": detected_issues,
            "suggested_actions": suggested_actions,
            "recommendations": suggested_actions,
            "confidence": max(0, min(100, int(confidence or 80))),
            "updated_at": time.time(),
            "llm_used": llm_used,
            "llm_error": llm_error,
            "llm_skip_retry": (not llm_used and "not configured" in llm_error.lower()),
            "message": message,
        }
        analysis_cache[section_id] = analysis_payload
        session.meta["ai_section_analysis_cache"] = analysis_cache
        session.touch()
        store.save(session)
        return _analysis_response_payload(
            session_id=session_id,
            section_id=section_id,
            node=node,
            heading=heading,
            cached_or_live=analysis_payload,
            cache_hit=False,
        )

    @router.post("/session/{session_id}/section/suggestion")
    async def section_suggestion_action(session_id: str, request: RewriteSectionSuggestionActionRequest):
        try:
            session = store.load(session_id)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        section_id = str(request.section_id or "").strip()
        action = str(request.action or "").strip().lower()
        suggestion_id = str(request.suggestion_id or "").strip()
        session.meta = dict(session.meta or {})
        analysis_cache = dict(session.meta.get("ai_section_analysis_cache") or {})
        cached = dict(analysis_cache.get(section_id) or {})
        if not cached:
            raise HTTPException(status_code=404, detail="No AI analysis is available for this section.")
        suggestions = [
            item
            for item in list(cached.get("suggested_actions") or cached.get("recommendations") or [])
            if isinstance(item, dict)
        ]
        pending = [
            item for item in suggestions if str(item.get("status") or "pending").lower() == "pending"
        ]
        applied_ids: list[str] = []
        rejected_ids: list[str] = []

        def mark_status(target_id: str, status: str) -> dict[str, Any] | None:
            for item in suggestions:
                if str(item.get("suggestion_id") or "") == target_id:
                    item["status"] = status
                    return item
            return None

        if action == "reject":
            if not suggestion_id:
                raise HTTPException(status_code=400, detail="suggestion_id is required for reject.")
            found = mark_status(suggestion_id, "rejected")
            if found is None:
                raise HTTPException(status_code=404, detail="Suggestion not found.")
            rejected_ids.append(suggestion_id)
        elif action in {"apply", "apply_all"}:
            targets = pending if action == "apply_all" else [
                item for item in pending if str(item.get("suggestion_id") or "") == suggestion_id
            ]
            if action == "apply" and not suggestion_id:
                raise HTTPException(status_code=400, detail="suggestion_id is required for apply.")
            if action == "apply" and not targets:
                raise HTTPException(status_code=404, detail="Suggestion not found or already handled.")
            for item in targets:
                ok = _apply_ai_suggestion_to_working_document(
                    session, section_id=section_id, suggestion=item
                )
                if ok:
                    item["status"] = "applied"
                    applied_ids.append(str(item.get("suggestion_id") or ""))
                else:
                    # Keep pending if text no longer matches; surface as skipped.
                    item["status"] = "skipped"
                    item["apply_error"] = "Could not locate suggestion text in the working document."
        else:
            raise HTTPException(status_code=400, detail="Unsupported action.")

        remaining = [
            item for item in suggestions if str(item.get("status") or "pending").lower() == "pending"
        ]
        # Refresh content hash so cache stays valid against updated working text.
        section_blocks = [
            paragraph
            for paragraph in (session.ensure_preview().get("paragraphs") or [])
            if str(paragraph.get("section_id") or "") == section_id
        ]
        heading = str(cached.get("section_heading") or "")
        node = next(
            (
                item
                for item in list((session.meta or {}).get("outline_nodes") or [])
                if str(item.get("section_id") or "") == section_id
            ),
            None,
        )
        if node is not None:
            heading = str(node.get("heading") or heading)
        content_hash = _section_content_hash(section_id, heading, section_blocks)
        cached.update(
            {
                "content_hash": content_hash,
                "section_heading": heading,
                "suggested_actions": suggestions,
                "recommendations": remaining,
                "detected_issues": _detected_issues_from_suggestions(remaining),
                "updated_at": time.time(),
            }
        )
        analysis_cache[section_id] = cached
        session.meta["ai_section_analysis_cache"] = analysis_cache
        if applied_ids:
            session.meta["final_preview_ready"] = False
            session.meta["preview_stale"] = True
            session.meta["preview_pdf_refreshing"] = False
        session.touch()
        store.save(session)
        nodes = list((session.meta or {}).get("outline_nodes") or [])
        resolved_node = node or next(
            (item for item in nodes if str(item.get("section_id") or "") == section_id),
            {"number": cached.get("section_number") or ""},
        )
        payload = _analysis_response_payload(
            session_id=session_id,
            section_id=section_id,
            node=resolved_node,
            heading=heading,
            cached_or_live=cached,
            cache_hit=False,
        )
        payload.update(
            {
                "applied_suggestion_ids": applied_ids,
                "rejected_suggestion_ids": rejected_ids,
                "preview_blocks": build_preview_blocks(session),
                "preview_document": session.ensure_preview(),
                "regenerated": False,
                "preview_stale": bool((session.meta or {}).get("preview_stale")),
                "final_preview_ready": bool((session.meta or {}).get("final_preview_ready")),
            }
        )
        return payload

    @router.post("/session/{session_id}/section/content")
    async def save_section_content(
        session_id: str,
        request: RewriteSectionSaveRequest,
        background_tasks: BackgroundTasks,
    ):
        try:
            session = store.load(session_id)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        nodes = _ensure_outline_nodes(session)
        section_id = str(request.section_id or "").strip()
        node = next((item for item in nodes if str(item.get("section_id") or "") == section_id), None)
        if node is None:
            raise HTTPException(status_code=404, detail="Selected section was not found.")
        if request.heading is not None:
            heading = _sanitize_outline_heading(str(request.heading or "").strip()) or "Untitled Section"
            node["heading"] = heading
        paragraphs = list((session.ensure_preview().get("paragraphs") or []))
        heading_paragraph_id = str(node.get("paragraph_id") or "")
        heading_index = next(
            (idx for idx, paragraph in enumerate(paragraphs) if str(paragraph.get("paragraph_id") or "") == heading_paragraph_id),
            -1,
        )
        if heading_index < 0:
            # Recreate a missing heading anchor so section edits stay mapped by section_id.
            number = str(node.get("number") or "").strip()
            heading_text = str(node.get("heading") or "Untitled Section").strip() or "Untitled Section"
            display = f"{number} {heading_text}".strip() if number else heading_text
            heading_paragraph = {
                "paragraph_id": heading_paragraph_id or f"heading-{section_id}",
                "paragraph_number": 0,
                "text": display,
                "style_name": "Heading 1",
                "is_heading": True,
                "section_id": section_id,
                "block_type": "text",
                "page_number": 1,
            }
            if not heading_paragraph_id:
                heading_paragraph_id = str(heading_paragraph["paragraph_id"])
                node["paragraph_id"] = heading_paragraph_id
            paragraphs.append(heading_paragraph)
            heading_index = len(paragraphs) - 1
        else:
            # Ensure the heading row cannot be treated as body content during replace.
            paragraphs[heading_index]["is_heading"] = True
            paragraphs[heading_index]["section_id"] = section_id
            if not str(paragraphs[heading_index].get("paragraph_id") or "").strip():
                paragraphs[heading_index]["paragraph_id"] = heading_paragraph_id

        # Replace only the heading→next-heading span. Never wipe earlier cover/title
        # paragraphs that may incorrectly share the same section_id.
        para_index = {
            str(item.get("paragraph_id") or ""): idx
            for idx, item in enumerate(paragraphs)
            if str(item.get("paragraph_id") or "")
        }
        next_heading_index = len(paragraphs)
        current_level = int(node.get("level", 1) or 1)
        for other in nodes:
            if str(other.get("section_id") or "") == section_id:
                continue
            other_pid = str(other.get("paragraph_id") or "")
            other_idx = para_index.get(other_pid, -1)
            if other_idx <= heading_index:
                continue
            if int(other.get("level", 1) or 1) > current_level:
                continue
            next_heading_index = other_idx
            break

        preserved: list[dict[str, Any]] = []
        for idx, paragraph in enumerate(paragraphs):
            pid = str(paragraph.get("paragraph_id") or "")
            if pid == heading_paragraph_id:
                paragraph = dict(paragraph)
                paragraph["is_heading"] = True
                paragraph["section_id"] = section_id
                preserved.append(paragraph)
                continue
            if heading_index < idx < next_heading_index:
                # Drop current section body; replaced by authored blocks below.
                continue
            preserved.append(paragraph)
        heading_index_preserved = next(
            (idx for idx, paragraph in enumerate(preserved) if str(paragraph.get("paragraph_id") or "") == heading_paragraph_id),
            len(preserved) - 1,
        )
        body_blocks = _build_authored_body_paragraphs(
            session,
            section_id=section_id,
            paragraph_id_seed=heading_paragraph_id,
            content_blocks=list(request.content_blocks or []),
            report_dir=report_dir,
        )
        insert_at = max(0, heading_index_preserved + 1)
        updated_paragraphs = preserved[:insert_at] + body_blocks + preserved[insert_at:]
        session.preview_document = {"paragraphs": updated_paragraphs}
        # Keep source section numbers unless the user edited outline structure.
        if bool((session.meta or {}).get("outline_structure_edited")):
            nodes = _renumber_outline_nodes(nodes)
            _sync_outline_headings_to_preview(session, nodes)
        elif request.heading is not None:
            number = str(node.get("number") or "").strip()
            heading_text = str(node.get("heading") or "").strip()
            display = f"{number} {heading_text}".strip() if number else heading_text
            for paragraph in updated_paragraphs:
                if str(paragraph.get("paragraph_id") or "") == heading_paragraph_id:
                    paragraph["text"] = display
                    break
            node["source_text"] = display
        _rebuild_section_map_from_outline(session, nodes)
        session.meta = dict(session.meta or {})
        session.meta["outline_nodes"] = copy.deepcopy(nodes)
        session.meta["selected_section_id"] = section_id
        session.selected_section_id = section_id
        session.meta["manual_edit_log"] = dict(session.meta.get("manual_edit_log") or {})
        section_log = dict((session.meta["manual_edit_log"] or {}).get(section_id) or {})
        section_log["last_saved_at"] = time.time()
        section_log["block_count"] = len(body_blocks)
        session.meta["manual_edit_log"][section_id] = section_log
        analysis_cache = dict(session.meta.get("ai_section_analysis_cache") or {})
        analysis_cache.pop(section_id, None)
        session.meta["ai_section_analysis_cache"] = analysis_cache

        preview_docx = _preview_docx_path(report_dir, session.run_id)
        _export_session_preview_docx(session, preview_docx)
        session.meta["preview_docx_path"] = str(preview_docx.resolve())
        session.meta["preview_applied_count"] = len(session.accepted_changes or [])
        session.meta["final_preview_ready"] = False
        session.meta["preview_stale"] = True
        _invalidate_preview_pdf_cache(report_dir, session.run_id)
        session.meta["preview_pdf_refreshing"] = False
        session.meta.pop("preview_pdf_error", None)
        preview_pdf_pending = False
        session.touch()
        store.save(session)
        return {
            "session_id": session_id,
            "section_id": section_id,
            "outline_nodes": list((session.meta or {}).get("outline_nodes") or []),
            "section_map": list(session.section_map or []),
            "preview_document": copy.deepcopy(session.ensure_preview()),
            "preview_blocks": build_preview_blocks(session),
            "preview_pdf_url": f"/optimizer/rewrite/session/{session.session_id}/preview/pdf",
            "preview_docx_url": f"/optimizer/rewrite/session/{session.session_id}/preview/docx",
            "preview_pdf_pending": preview_pdf_pending,
            "preview_pdf_ready": False,
            "preview_stale": True,
            "final_preview_ready": False,
        }

    @router.post("/session/{session_id}/decision")
    async def record_decision(
        session_id: str,
        request: RewriteDecisionRequest,
        background_tasks: BackgroundTasks,
    ):
        storage_path = str(store._session_path(session_id))
        try:
            session = store.load(session_id)
        except FileNotFoundError as exc:
            logger.error(
                "decision_lookup session_id=%s suggestion_id=%s storage=%s retrieval=SuggestionStore.load FAIL: %s",
                session_id,
                request.suggestion_id,
                storage_path,
                exc,
            )
            raise HTTPException(status_code=404, detail=str(exc)) from exc

        existing_ids = [str(item.get("suggestion_id") or "") for item in (session.llm_suggestions or [])]
        logger.info(
            "decision_lookup session_id=%s suggestion_id=%s decision=%s "
            "storage=SuggestionStore.llm_suggestions path=%s existing_count=%s existing_ids=%s",
            session_id,
            request.suggestion_id,
            request.decision,
            storage_path,
            len(existing_ids),
            existing_ids[:40],
        )

        suggestion = next(
            (
                item
                for item in session.llm_suggestions
                if str(item.get("suggestion_id") or "") == str(request.suggestion_id or "")
            ),
            None,
        )
        if suggestion is None:
            detail = {
                "message": "Suggestion not found.",
                "session_id": session_id,
                "requested_suggestion_id": request.suggestion_id,
                "storage": "RewriteSession.llm_suggestions",
                "storage_path": storage_path,
                "suggestion_count": len(existing_ids),
                "existing_suggestion_ids": existing_ids,
                "existing_statuses": [
                    {
                        "suggestion_id": str(item.get("suggestion_id") or ""),
                        "status": str(item.get("status") or ""),
                        "issue_id": str(item.get("issue_id") or ""),
                        "section_id": str(item.get("section_id") or ""),
                    }
                    for item in (session.llm_suggestions or [])[:40]
                ],
            }
            logger.error("decision_not_found %s", detail)
            raise HTTPException(status_code=404, detail=detail)

        status = str(suggestion.get("status") or "").lower()
        logger.info(
            "decision_found session_id=%s suggestion_id=%s status=%s accept_disabled=%s retrieval=llm_suggestions",
            session_id,
            suggestion.get("suggestion_id"),
            status,
            suggestion.get("accept_disabled"),
        )
        # Idempotent Accept/Reject: never re-apply an already decided rewrite (prevents preview duplication).
        if request.decision == "accept" and status == "accepted":
            return {
                "session_id": session.session_id,
                "decision": request.decision,
                "suggestion_id": suggestion.get("suggestion_id"),
                "status": "accepted",
                "preview_mode": "docx_html",
                "preview_refresh": False,
                "preview_html_url": f"/optimizer/rewrite/session/{session.session_id}/preview/html",
                "preview_blocks": build_preview_blocks(session),
                "preview_html_fragments": {},
                "changed_paragraph_ids": _changed_paragraph_ids_for_suggestion(suggestion),
                "changed_page_numbers": [],
                "scroll_to_page": None,
                "audit_log": session.audit_log,
                "apply_diagnostics": (session.meta or {}).get("last_apply_diagnostics"),
                "preview_docx_url": f"/optimizer/rewrite/session/{session.session_id}/preview/docx",
                "preview_pdf_url": f"/optimizer/rewrite/session/{session.session_id}/preview/pdf",
                "preview_pdf_ready": False,
                "preview_pdf_pending": False,
                "llm_suggestions": list(session.llm_suggestions or []),
                "validated_suggestions": list(session.llm_suggestions or []),
                "accepted_changes": list(session.accepted_changes or []),
                "rejected_changes": list(session.rejected_changes or []),
                "idempotent": True,
            }
        if request.decision == "reject" and status == "rejected":
            return {
                "session_id": session.session_id,
                "decision": request.decision,
                "suggestion_id": suggestion.get("suggestion_id"),
                "status": "rejected",
                "preview_mode": "docx_html",
                "preview_refresh": False,
                "preview_html_url": f"/optimizer/rewrite/session/{session.session_id}/preview/html",
                "preview_blocks": build_preview_blocks(session),
                "preview_html_fragments": {},
                "changed_paragraph_ids": [],
                "changed_page_numbers": [],
                "scroll_to_page": None,
                "audit_log": session.audit_log,
                "apply_diagnostics": (session.meta or {}).get("last_apply_diagnostics"),
                "preview_docx_url": f"/optimizer/rewrite/session/{session.session_id}/preview/docx",
                "preview_pdf_url": f"/optimizer/rewrite/session/{session.session_id}/preview/pdf",
                "preview_pdf_ready": False,
                "preview_pdf_pending": False,
                "llm_suggestions": list(session.llm_suggestions or []),
                "validated_suggestions": list(session.llm_suggestions or []),
                "accepted_changes": list(session.accepted_changes or []),
                "rejected_changes": list(session.rejected_changes or []),
                "idempotent": True,
            }
        if request.decision == "accept" and (
            status in {"failed_validation", "blocked", "skipped"} or suggestion.get("accept_disabled")
        ):
            raise HTTPException(
                status_code=400,
                detail={
                    "message": "Suggestion failed validation and cannot be accepted.",
                    "session_id": session_id,
                    "suggestion_id": suggestion.get("suggestion_id"),
                    "status": status,
                    "diagnostics": suggestion.get("diagnostics") or {},
                    "validation_report": suggestion.get("validation_report") or {},
                },
            )

        html_fragments: dict[str, str] = {}
        changed_ids: list[str] = []
        changed_pages: list[int] = []
        scroll_to_page: int | None = None
        preview_refresh = False
        accept_perf: dict[str, float] = {}
        t_accept = time.perf_counter()
        if request.decision == "accept":
            try:
                t0 = time.perf_counter()
                session.preview_document = apply_suggestion(session.ensure_preview(), suggestion)
                accept_perf["change_applier_ms"] = (time.perf_counter() - t0) * 1000.0
            except ValueError as exc:
                # Invalid suggestion payload/action; surface a user-friendly error instead of 500.
                logger.warning(
                    "Could not apply suggestion %s for session %s: %s",
                    suggestion.get("suggestion_id"),
                    session_id,
                    exc,
                )
                raise HTTPException(status_code=400, detail=f"Could not apply suggestion: {exc}") from exc
            except Exception as exc:
                logger.exception(
                    "Unexpected error applying suggestion %s for session %s",
                    suggestion.get("suggestion_id"),
                    session_id,
                )
                raise HTTPException(status_code=500, detail=f"Could not apply suggestion: {exc}") from exc
            suggestion["status"] = "accepted"
            session.accepted_changes = _dedupe_change_list(session.accepted_changes, suggestion.get("suggestion_id"))
            session.rejected_changes = _dedupe_change_list(session.rejected_changes, suggestion.get("suggestion_id"))
            session.accepted_changes.append(copy.deepcopy(suggestion))
            log_decision(session, suggestion=suggestion, decision="accept", user_id=request.user_id)
            source_path = uploaded_document_path(session.run_id)
            source_is_pdf = source_path.suffix.lower() == ".pdf"
            apply_diag: dict[str, Any] = {}
            if source_is_pdf:
                # PDF review: apply to reflow model only. DOCX mutator path is not used
                # for PDF review rendering (keeps DOCX pipeline code untouched).
                try:
                    from rewrite_engine.pdf_review import apply_accepted_changes_to_pdf_review

                    t0 = time.perf_counter()
                    model = apply_accepted_changes_to_pdf_review(
                        source_pdf=source_path,
                        report_dir=report_dir,
                        run_id=session.run_id,
                        accepted_changes=list(session.accepted_changes or []),
                    )
                    accept_perf["document_mutation_ms"] = (time.perf_counter() - t0) * 1000.0
                    apply_diag = {
                        "preview_and_export_source": "pdf_review_reflow",
                        "pdf_review_blocks": len(model.blocks),
                        "pipeline": "pdf_review",
                    }
                except Exception as exc:
                    logger.exception("PDF review model apply failed for session %s", session_id)
                    raise HTTPException(
                        status_code=500,
                        detail=f"Could not apply suggestion to PDF review model: {exc}",
                    ) from exc
            else:
                try:
                    t0 = time.perf_counter()
                    _ensure_working_preview_docx(
                        session=session,
                        report_dir=report_dir,
                        uploaded_document_path=uploaded_document_path,
                        source_docx_for_apply=source_docx_for_apply,
                    )
                    accept_perf["document_mutation_ms"] = (time.perf_counter() - t0) * 1000.0
                except Exception as exc:
                    logger.exception("Could not update working preview DOCX for session %s", session_id)
                    detail = str(exc)
                    if "Permission denied" in detail or "Could not save preview DOCX" in detail:
                        detail = (
                            "Could not update preview DOCX because the file is locked. "
                            "Close Microsoft Word if it is open, then try Accept again."
                        )
                    raise HTTPException(status_code=500, detail=detail) from exc
                apply_diag = dict(suggestion.get("apply_diagnostics") or {})
                if session.accepted_changes:
                    last_accepted = session.accepted_changes[-1]
                    if suggestion.get("apply_diagnostics"):
                        last_accepted["apply_diagnostics"] = dict(suggestion.get("apply_diagnostics") or {})
                        apply_diag = dict(last_accepted.get("apply_diagnostics") or {})
                apply_diag = {
                    "preview_and_export_source": "working_preview_docx",
                    **apply_diag,
                }
            session.meta = dict(session.meta or {})
            session.meta["last_apply_diagnostics"] = {
                "suggestion_id": suggestion.get("suggestion_id"),
                "action": suggestion.get("action"),
                **apply_diag,
            }
            logger.info(
                "accept_apply_diagnostics session_id=%s suggestion_id=%s diagnostics=%s",
                session_id,
                suggestion.get("suggestion_id"),
                session.meta.get("last_apply_diagnostics"),
            )
            _invalidate_preview_pdf_cache(report_dir, session.run_id)
            session.meta = dict(session.meta or {})
            session.meta.pop("preview_pdf_token", None)
            # Document state is updated; Preview UI rebuilds only when user clicks Generate.
            session.meta["final_preview_ready"] = False
            session.meta["preview_stale"] = True
            session.meta["preview_pdf_refreshing"] = False
            changed_ids = _changed_paragraph_ids_for_suggestion(suggestion)
            changed_pages = _page_numbers_for_paragraph_ids(session, changed_ids)
            scroll_to_page = changed_pages[0] if changed_pages else None
            preview_refresh = False
        else:
            suggestion["status"] = "rejected"
            session.rejected_changes = _dedupe_change_list(session.rejected_changes, suggestion.get("suggestion_id"))
            session.accepted_changes = _dedupe_change_list(session.accepted_changes, suggestion.get("suggestion_id"))
            session.rejected_changes.append(copy.deepcopy(suggestion))
            log_decision(session, suggestion=suggestion, decision="reject", user_id=request.user_id)

        session.touch()
        t0 = time.perf_counter()
        preview_pdf_ready = False
        preview_pdf_pending = False
        already_refreshing = False
        source_is_pdf_for_response = False
        try:
            source_is_pdf_for_response = uploaded_document_path(session.run_id).suffix.lower() == ".pdf"
        except Exception:
            source_is_pdf_for_response = False
        if request.decision == "accept":
            session.meta = dict(session.meta or {})
            session.meta["final_preview_ready"] = False
            session.meta["preview_stale"] = True
            session.meta["preview_pdf_refreshing"] = False
            session.meta.pop("preview_pdf_error", None)
        store.save(session)
        accept_perf["session_save_ms"] = (time.perf_counter() - t0) * 1000.0
        logger.info(
            "decision_saved session_id=%s suggestion_id=%s status=%s storage=SuggestionStore.llm_suggestions path=%s",
            session_id,
            suggestion.get("suggestion_id"),
            suggestion.get("status"),
            storage_path,
        )
        try:
            preview_chars = sum(len(str(p.get("text") or "")) for p in (session.preview_document.get("paragraphs") or []))
        except Exception:
            preview_chars = 0
        logger.info(
            "Preview sizes: decision=%s suggestion_id=%s preview_total_chars=%s",
            request.decision,
            suggestion.get("suggestion_id"),
            preview_chars,
        )
        if _dev_session_active():
            # Sole suggestion source remains RewriteSession.llm_suggestions — do not mirror into OptimizationSession.
            dev_session_store.update_preview(
                session.run_id,
                session.preview_document,
                audit_log=session.audit_log,
            )
        # Do not auto-schedule PDF refresh — Generate rebuilds the Preview panel.
        t0 = time.perf_counter()
        preview_blocks = build_preview_blocks(session)
        accept_perf["preview_blocks_ms"] = (time.perf_counter() - t0) * 1000.0
        accept_perf["total_ms"] = (time.perf_counter() - t_accept) * 1000.0
        if request.decision == "accept":
            logger.info(
                "accept_perf session_id=%s suggestion_id=%s "
                "change_applier_ms=%.1f document_mutation_ms=%.1f session_save_ms=%.1f "
                "preview_blocks_ms=%.1f total_ms=%.1f pdf_pending=%s",
                session_id,
                suggestion.get("suggestion_id"),
                accept_perf.get("change_applier_ms", 0.0),
                accept_perf.get("document_mutation_ms", 0.0),
                accept_perf.get("session_save_ms", 0.0),
                accept_perf.get("preview_blocks_ms", 0.0),
                accept_perf.get("total_ms", 0.0),
                preview_pdf_pending,
            )
        return {
            "session_id": session.session_id,
            "decision": request.decision,
            "suggestion_id": suggestion.get("suggestion_id"),
            "status": suggestion.get("status"),
            "preview_mode": "pdf" if source_is_pdf_for_response else "docx_html",
            "preview_refresh": preview_refresh,
            "preview_stale": bool((session.meta or {}).get("preview_stale")),
            "final_preview_ready": bool((session.meta or {}).get("final_preview_ready")),
            "preview_html_url": f"/optimizer/rewrite/session/{session.session_id}/preview/html",
            "preview_blocks": preview_blocks,
            "preview_html_fragments": html_fragments,
            "changed_paragraph_ids": changed_ids,
            "changed_page_numbers": changed_pages if request.decision == "accept" else [],
            "scroll_to_page": scroll_to_page if request.decision == "accept" else None,
            "audit_log": session.audit_log,
            "apply_diagnostics": (session.meta or {}).get("last_apply_diagnostics"),
            "preview_docx_url": f"/optimizer/rewrite/session/{session.session_id}/preview/docx",
            "preview_pdf_url": f"/optimizer/rewrite/session/{session.session_id}/preview/pdf",
            "preview_pdf_ready": preview_pdf_ready,
            "preview_pdf_pending": preview_pdf_pending,
            "source_is_pdf": source_is_pdf_for_response,
            "accept_perf_ms": accept_perf if request.decision == "accept" else None,
            "llm_suggestions": list(session.llm_suggestions or []),
            "validated_suggestions": list(session.llm_suggestions or []),
            "accepted_changes": list(session.accepted_changes or []),
            "rejected_changes": list(session.rejected_changes or []),
        }

    @router.post("/session/{session_id}/export")
    async def export_preview_docx(session_id: str):
        """Download the already-generated Preview DOCX (same artifact shown after Generate)."""
        try:
            session = store.load(session_id)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

        if not bool((session.meta or {}).get("final_preview_ready")):
            raise HTTPException(
                status_code=409,
                detail="Preview has not been generated yet. Click Generate first.",
            )
        preview_docx = _preview_docx_path(report_dir, session.run_id)
        if not preview_docx.is_file():
            raise HTTPException(
                status_code=409,
                detail="Generated Preview DOCX was not found. Click Generate again.",
            )
        preview_docx_url = f"/optimizer/rewrite/session/{session.session_id}/preview/docx?generated_only=1"
        return {
            "session_id": session.session_id,
            "run_id": session.run_id,
            "filename": f"rewrite-preview-{session.run_id}.docx",
            "download_url": preview_docx_url,
            "preview_url": preview_docx_url,
            "source_docx": preview_docx.name,
            "final_preview_ready": True,
        }

    @router.get("/health")
    async def rewrite_health(probe: bool = Query(True, description="Perform live LLM connectivity probe")):
        from rewrite_pipeline.env_verify import active_rewrite_runtime_config
        from rewrite_pipeline.health import run_health_check

        report = await run_health_check(probe_api=probe)
        payload = report.to_dict()
        payload["active_rewrite_config"] = active_rewrite_runtime_config()
        return payload

    @router.get("/runtime-config")
    async def rewrite_runtime_config():
        """Prove which rewrite_pipeline module + budgets the live process is using."""
        from rewrite_pipeline.env_verify import active_rewrite_runtime_config

        return active_rewrite_runtime_config()

    @router.get("/diagnostics/{session_id}")
    async def rewrite_session_diagnostics(session_id: str):
        from rewrite_pipeline.diagnostics import summarize_session_diagnostics
        from rewrite_pipeline.env_verify import last_verification

        try:
            session = store.load(session_id)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        session = _ensure_suggestion_partition(session, store)
        summary = summarize_session_diagnostics(
            list(session.llm_suggestions or []),
            failed_suggestions=list(session.failed_suggestions or []),
        )
        return {
            "session_id": session.session_id,
            "run_id": session.run_id,
            "llm_mode": (session.meta or {}).get("llm_mode"),
            "pipeline": (session.meta or {}).get("pipeline"),
            "suggestions_error": (session.meta or {}).get("suggestions_error"),
            "startup_verification": last_verification(),
            "validated_count": len(session.llm_suggestions or []),
            "rejected_suggestions_count": len(session.failed_suggestions or []),
            "rewrite_summary": summary.get("rewrite_summary"),
            "failure_reasons": summary.get("failure_reasons"),
            "failed_suggestions": list(session.failed_suggestions or []),
            "validated_suggestions": [
                {
                    "suggestion_id": item.get("suggestion_id"),
                    "status": item.get("status"),
                    "issue_type": item.get("issue_type"),
                    "section_id": item.get("section_id"),
                    "action": item.get("action"),
                }
                for item in (session.llm_suggestions or [])
            ],
            "summary": summary,
            "meta_diagnostics": (session.meta or {}).get("diagnostics_summary"),
            "rewrite_filter_summary": (session.meta or {}).get("rewrite_filter_summary"),
        }

    return router

