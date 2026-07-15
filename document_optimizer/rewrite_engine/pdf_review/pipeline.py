"""Orchestrate PDF review: model cache, apply accepted edits, render preview PDF."""
from __future__ import annotations

import copy
import json
import logging
import shutil
import time
from pathlib import Path
from typing import Any

from rewrite_engine.pdf_review.applier import apply_accepted_changes, apply_suggestion_to_model
from rewrite_engine.pdf_review.model import PdfDocumentModel
from rewrite_engine.pdf_review.parser import parse_pdf_to_model
from rewrite_engine.pdf_review.renderer import render_model_to_pdf

logger = logging.getLogger(__name__)

# In-process caches so Accept never re-reads multi-MB JSON / re-parses PDF.
_BASE_MODEL_CACHE: dict[str, tuple[float, PdfDocumentModel]] = {}
_WORKING_MODEL_CACHE: dict[str, tuple[int, PdfDocumentModel]] = {}


def pdf_review_model_path(report_dir: Path, run_id: str) -> Path:
    return report_dir / run_id / "pdf-review-model.json"


def pdf_review_base_path(report_dir: Path, run_id: str) -> Path:
    return report_dir / run_id / "pdf-review-model.base.json"


def pdf_review_media_dir(report_dir: Path, run_id: str) -> Path:
    path = report_dir / run_id / "pdf_review_media"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _cache_key(report_dir: Path, run_id: str) -> str:
    return f"{Path(report_dir).resolve()}::{run_id}"


def load_model(report_dir: Path, run_id: str) -> PdfDocumentModel | None:
    path = pdf_review_model_path(report_dir, run_id)
    if not path.is_file():
        return None
    try:
        return PdfDocumentModel.from_dict(json.loads(path.read_text(encoding="utf-8")))
    except Exception:
        logger.exception("Could not load PDF review model for run %s", run_id)
        return None


def save_model(report_dir: Path, run_id: str, model: PdfDocumentModel) -> Path:
    path = pdf_review_model_path(report_dir, run_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Compact JSON — Accept used to spend 100–150ms just pretty-printing.
    path.write_text(
        json.dumps(model.to_dict(), ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )
    key = _cache_key(report_dir, run_id)
    accept_count = int((model.meta or {}).get("accepted_count", -1) or -1)
    if accept_count >= 0:
        _WORKING_MODEL_CACHE[key] = (accept_count, copy.deepcopy(model))
    return path


def ensure_pdf_review_model(
    *,
    source_pdf: Path,
    report_dir: Path,
    run_id: str,
    force: bool = False,
) -> PdfDocumentModel:
    """Parse (or reload) the base PDF review model for a run."""
    from rewrite_engine.pdf_review.parser import MODEL_VERSION

    existing = None if force else load_model(report_dir, run_id)
    if existing is not None and existing.blocks:
        version = int((existing.meta or {}).get("model_version", 0) or 0)
        same_source = existing.source_path == str(source_pdf.resolve())
        if not force and same_source and version >= MODEL_VERSION:
            return existing
    t0 = time.perf_counter()
    model = parse_pdf_to_model(source_pdf, media_dir=pdf_review_media_dir(report_dir, run_id))
    parse_ms = (time.perf_counter() - t0) * 1000.0
    save_model(report_dir, run_id, model)
    # Also keep a pristine base copy for rebuilds after Accept.
    base_path = pdf_review_base_path(report_dir, run_id)
    base_path.write_text(
        json.dumps(model.to_dict(), ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )
    key = _cache_key(report_dir, run_id)
    _BASE_MODEL_CACHE[key] = (base_path.stat().st_mtime, copy.deepcopy(model))
    _WORKING_MODEL_CACHE[key] = (0, copy.deepcopy(model))
    logger.info(
        "PDF review model parsed run=%s blocks=%s parse_ms=%.1f (Accept must never re-parse)",
        run_id,
        len(model.blocks),
        parse_ms,
    )
    return model


def _load_base_model(report_dir: Path, run_id: str, source_pdf: Path) -> PdfDocumentModel:
    from rewrite_engine.pdf_review.parser import MODEL_VERSION

    key = _cache_key(report_dir, run_id)
    base_path = pdf_review_base_path(report_dir, run_id)
    if base_path.is_file():
        mtime = base_path.stat().st_mtime
        cached = _BASE_MODEL_CACHE.get(key)
        if cached is not None and cached[0] == mtime and cached[1].blocks:
            return copy.deepcopy(cached[1])
        try:
            t0 = time.perf_counter()
            model = PdfDocumentModel.from_dict(json.loads(base_path.read_text(encoding="utf-8")))
            load_ms = (time.perf_counter() - t0) * 1000.0
            version = int((model.meta or {}).get("model_version", 0) or 0)
            if version >= MODEL_VERSION and model.blocks:
                _BASE_MODEL_CACHE[key] = (mtime, copy.deepcopy(model))
                logger.info("PDF review base model loaded run=%s load_ms=%.1f", run_id, load_ms)
                return model
        except Exception:
            logger.exception("Corrupt base PDF review model for run %s; re-parsing", run_id)
    return ensure_pdf_review_model(source_pdf=source_pdf, report_dir=report_dir, run_id=run_id, force=True)


def apply_accepted_changes_to_pdf_review(
    *,
    source_pdf: Path,
    report_dir: Path,
    run_id: str,
    accepted_changes: list[dict[str, Any]],
) -> PdfDocumentModel:
    """
    Update the working review model for the current accepted set.

    Never re-extracts the uploaded PDF. Prefers incremental apply of the latest
    suggestion onto the cached working model when accept counts line up.
    """
    accepted = list(accepted_changes or [])
    target_count = len(accepted)
    key = _cache_key(report_dir, run_id)
    t_all = time.perf_counter()

    cached = _WORKING_MODEL_CACHE.get(key)
    if cached is not None and cached[0] == target_count and cached[1].blocks:
        logger.info(
            "PDF review model cache hit run=%s accepted=%s total_ms=%.1f",
            run_id,
            target_count,
            (time.perf_counter() - t_all) * 1000.0,
        )
        return copy.deepcopy(cached[1])

    # Incremental: working model has n-1 accepts → apply only the latest.
    if cached is not None and cached[0] == target_count - 1 and target_count > 0 and cached[1].blocks:
        t0 = time.perf_counter()
        working = copy.deepcopy(cached[1])
        working = apply_suggestion_to_model(working, accepted[-1])
        working.meta = dict(working.meta or {})
        working.meta["accepted_count"] = target_count
        apply_ms = (time.perf_counter() - t0) * 1000.0
        t0 = time.perf_counter()
        save_model(report_dir, run_id, working)
        save_ms = (time.perf_counter() - t0) * 1000.0
        logger.info(
            "PDF review incremental apply run=%s accepted=%s apply_ms=%.1f save_ms=%.1f total_ms=%.1f",
            run_id,
            target_count,
            apply_ms,
            save_ms,
            (time.perf_counter() - t_all) * 1000.0,
        )
        return working

    # Disk working model with matching accept count.
    existing = None
    path = pdf_review_model_path(report_dir, run_id)
    if path.is_file():
        try:
            existing = PdfDocumentModel.from_dict(json.loads(path.read_text(encoding="utf-8")))
            existing_count = int((existing.meta or {}).get("accepted_count", -1) or -1)
            if existing_count == target_count and existing.blocks:
                _WORKING_MODEL_CACHE[key] = (target_count, copy.deepcopy(existing))
                return existing
            if existing_count == target_count - 1 and target_count > 0 and existing.blocks:
                t0 = time.perf_counter()
                working = apply_suggestion_to_model(existing, accepted[-1])
                working.meta = dict(working.meta or {})
                working.meta["accepted_count"] = target_count
                apply_ms = (time.perf_counter() - t0) * 1000.0
                t0 = time.perf_counter()
                save_model(report_dir, run_id, working)
                save_ms = (time.perf_counter() - t0) * 1000.0
                logger.info(
                    "PDF review disk-incremental apply run=%s apply_ms=%.1f save_ms=%.1f",
                    run_id,
                    apply_ms,
                    save_ms,
                )
                return working
        except Exception:
            logger.exception("Could not incremental-load working model for run %s", run_id)

    # Full deterministic rebuild from cached base (still no PDF re-extract).
    t0 = time.perf_counter()
    base = _load_base_model(report_dir, run_id, source_pdf)
    load_ms = (time.perf_counter() - t0) * 1000.0
    t0 = time.perf_counter()
    updated = apply_accepted_changes(base, accepted)
    updated.meta = dict(updated.meta or {})
    updated.meta["accepted_count"] = target_count
    apply_ms = (time.perf_counter() - t0) * 1000.0
    t0 = time.perf_counter()
    save_model(report_dir, run_id, updated)
    save_ms = (time.perf_counter() - t0) * 1000.0
    logger.info(
        "PDF review full replay apply run=%s accepted=%s load_ms=%.1f apply_ms=%.1f save_ms=%.1f total_ms=%.1f",
        run_id,
        target_count,
        load_ms,
        apply_ms,
        save_ms,
        (time.perf_counter() - t_all) * 1000.0,
    )
    return updated


def render_pdf_review(
    *,
    source_pdf: Path,
    report_dir: Path,
    run_id: str,
    output_pdf: Path,
    accepted_changes: list[dict[str, Any]] | None = None,
    reuse_working_model: bool = True,
) -> Path:
    """
    Generate the review/download PDF from the reflow model.

    Preview and download must call this same function so bytes stay identical.
    When reuse_working_model=True (default), skips re-applying accepts if the
    working model already matches the accepted count.
    """
    accepted = list(accepted_changes or [])
    t_all = time.perf_counter()
    if not accepted:
        model = ensure_pdf_review_model(source_pdf=source_pdf, report_dir=report_dir, run_id=run_id)
        output_pdf.parent.mkdir(parents=True, exist_ok=True)
        if source_pdf.resolve() != output_pdf.resolve():
            shutil.copy2(source_pdf, output_pdf)
        return output_pdf

    model: PdfDocumentModel | None = None
    if reuse_working_model:
        key = _cache_key(report_dir, run_id)
        cached = _WORKING_MODEL_CACHE.get(key)
        if cached is not None and cached[0] == len(accepted) and cached[1].blocks:
            model = copy.deepcopy(cached[1])
        else:
            existing = load_model(report_dir, run_id)
            if existing is not None:
                existing_count = int((existing.meta or {}).get("accepted_count", -1) or -1)
                if existing_count == len(accepted) and existing.blocks:
                    model = existing

    if model is None:
        t0 = time.perf_counter()
        model = apply_accepted_changes_to_pdf_review(
            source_pdf=source_pdf,
            report_dir=report_dir,
            run_id=run_id,
            accepted_changes=accepted,
        )
        apply_ms = (time.perf_counter() - t0) * 1000.0
    else:
        apply_ms = 0.0

    t0 = time.perf_counter()
    rendered = render_model_to_pdf(model, output_pdf)
    render_ms = (time.perf_counter() - t0) * 1000.0
    logger.info(
        "PDF review render run=%s accepted=%s apply_ms=%.1f render_ms=%.1f total_ms=%.1f",
        run_id,
        len(accepted),
        apply_ms,
        render_ms,
        (time.perf_counter() - t_all) * 1000.0,
    )
    return rendered
