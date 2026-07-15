from __future__ import annotations

import asyncio
import json
import logging
import os
import queue
import shutil
import contextlib
import sys
import time
import uuid
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime
from pathlib import Path
import re
import zipfile
from typing import Any
from difflib import SequenceMatcher

from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

from pydantic import BaseModel, Field

BASE_DIR = Path(__file__).parent
BACKEND_ROOT = BASE_DIR.parent
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from analyzer import (
    SEMANTIC_MODEL_ALLOW_DOWNLOAD,
    SEMANTIC_MODEL_ENABLED,
    _load_sentence_transformer,
    analyze_text,
)
from content_filters import optimization_scope_metadata
from document_reader import document_page_count, read_document
from image_detection import (
    build_side_by_side_solution,
    cropped_image_path_for_merge,
    detect_blank_workspace_solution_with_fallback,
)
from llm_integration import (
    LLMReviewError,
    azure_env_llm_config,
    generate_llm_review,
    llm_capabilities,
)
from report_generator import build_report_html, generate_reports

try:
    from core.config import get_settings as _get_platform_settings
    from core.runtime import is_development_session_mode as _is_development_session_mode
except ImportError:  # pragma: no cover - standalone optimizer tests
    _get_platform_settings = None
    _is_development_session_mode = None

from dev_session_routes import create_dev_session_router
from optimization_session import OptimizationSessionStore


UPLOAD_DIR = BASE_DIR / "uploads"
REPORT_DIR = BASE_DIR / "reports"
EVIDENCE_DIR = BASE_DIR / "evidence"
UI_DIR = BASE_DIR / "ui"
DEV_SESSION_STORE = OptimizationSessionStore(REPORT_DIR)
ANALYSIS_WORKERS = max(1, int(os.getenv("ANALYSIS_WORKERS", "5")))
USE_PROCESS_POOL = str(os.getenv("ANALYSIS_USE_PROCESS_POOL", "0")).strip().lower() in {"1", "true", "yes", "on"}
MAX_FILE_SIZE_BYTES = 100 * 1024 * 1024
analysis_executor: ProcessPoolExecutor | None = None
analysis_stream_lock: asyncio.Lock | None = None
analysis_model_lock: asyncio.Lock | None = None
EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
logger = logging.getLogger(__name__)

POINTS = [
    {
        "id": "semantic_redundancy",
        "title": "Semantic redundancy",
        "short_label": "Semantic redundancy",
        "issue_types": {"semantic_redundancy"},
        "action_label": "Merge",
    },
    {
        "id": "low_information_density",
        "title": "Low information density",
        "short_label": "Low information density",
        "issue_types": {"low_information_density"},
        "action_label": "Rewrite",
    },
    {
        "id": "verbosity_wordiness",
        "title": "Verbosity / wordiness",
        "short_label": "Verbosity",
        "issue_types": {"verbosity_wordiness", "over_explanation"},
        "action_label": "Rewrite",
    },
    {
        "id": "structural_misfit",
        "title": "Structural misfit",
        "short_label": "Structural misfit",
        "issue_types": {"structural_misfit"},
        "action_label": "Convert",
    },
    {
        "id": "section_level_duplication",
        "title": "Section-level duplication",
        "short_label": "Section duplication",
        "issue_types": {"section_level_duplication"},
        "action_label": "Merge",
    },
    {
        "id": "merge_content",
        "title": "Merge content",
        "short_label": "Merge content",
        "issue_types": {"merge_content"},
        "action_label": "Merge",
    },
    {
        "id": "irrelevant_content",
        "title": "Irrelevant content",
        "short_label": "Irrelevant content",
        "issue_types": {"irrelevant_content"},
        "action_label": "Remove",
    },
    {
        "id": "repeated_definitions",
        "title": "Repeated definitions",
        "short_label": "Repeated definitions",
        "issue_types": {"repeated_definitions"},
        "action_label": "Merge",
    },
    {
        "id": "flow_breaks",
        "title": "Flow breaks",
        "short_label": "Flow breaks",
        "issue_types": {"flow_breaks"},
        "action_label": "Reorder",
    },
    {
        "id": "passive_voice_overuse",
        "title": "Passive voice overuse",
        "short_label": "Passive voice",
        "issue_types": {"passive_voice_overuse"},
        "action_label": "Rewrite",
    },
    {
        "id": "formatting_inefficiency",
        "title": "Line spacing / blank space reduction",
        "short_label": "Spacing",
        "issue_types": {"formatting_inefficiency"},
        "action_label": "Tighten",
    },
    {
        "id": "image_optimization",
        "title": "Image optimization",
        "short_label": "Images",
        "issue_types": {"image_detection"},
        "action_label": "Optimize",
    },
    {
        "id": "table_padding",
        "title": "Table padding",
        "short_label": "Table padding",
        "issue_types": {"table_padding"},
        "action_label": "Tighten",
    },
]

app = FastAPI(title="Document Optimizer")
app.mount("/static", StaticFiles(directory=str(UI_DIR)), name="static")
app.mount("/evidence", StaticFiles(directory=str(EVIDENCE_DIR)), name="evidence")


def _verify_runtime_dependencies() -> None:
    missing: list[str] = []
    try:
        import cv2  # noqa: F401
    except Exception:
        missing.append("opencv-python-headless")
    try:
        import pdfplumber  # noqa: F401
    except Exception:
        missing.append("pdfplumber")

    if not missing:
        return

    packages = " ".join(missing)
    raise RuntimeError(
        "Missing required runtime dependency: "
        f"{packages}. Start the app with the project virtual environment, or reinstall dependencies:\n"
        r".\.venv\Scripts\python.exe -m pip install -r requirements.txt"
        "\n"
        r".\.venv\Scripts\python.exe -m uvicorn main:app --reload"
    )


@app.on_event("startup")
async def startup() -> None:
    """Validate runtime dependencies, then start optional analysis workers."""
    _verify_runtime_dependencies()

    # Dump registered routes so analyze/suggestion path mismatches are obvious at boot.
    try:
        print("======== Registered Document Optimizer Routes ========")
        analyze_paths: list[str] = []
        for route in app.routes:
            path = getattr(route, "path", None)
            methods = sorted(getattr(route, "methods", None) or [])
            if not path:
                continue
            method_label = ",".join(methods) if methods else type(route).__name__
            print(f"  {method_label:20} {path}")
            if "section/analyze" in str(path):
                analyze_paths.append(str(path))
        print("-------- Route prefix summary --------")
        print("  rewrite_routes.APIRouter prefix: /rewrite")
        print("  document_optimizer include_router(...): no extra prefix")
        print("  backend main.py mount: /optimizer  -> full path prefix /optimizer/rewrite")
        if analyze_paths:
            for path in analyze_paths:
                print(f"  Registered analyze route on optimizer app: {path}")
                print(f"  Final path behind backend mount: /optimizer{path}")
                print(f"  Frontend should call: /optimizer{path}  (or /api/optimizer{path} via nginx /api strip)")
        else:
            print("  WARNING: POST .../section/analyze was NOT found in registered routes")
        print("====================================================")
    except Exception as exc:
        print(f"Could not dump registered routes: {exc}")

    # Rewrite pipeline: verify LLM env + connectivity (never silent).
    try:
        from rewrite_pipeline.env_verify import active_rewrite_runtime_config, verify_llm_runtime

        report = await verify_llm_runtime(probe_api=True)
        print(report.get("banner") or "")
        runtime_cfg = active_rewrite_runtime_config()
        print("======== Active Rewrite Configuration ========")
        print(f"LLM client build: {runtime_cfg.get('llm_client_build_id')}")
        print(f"LLM client path:  {runtime_cfg.get('llm_client_module_path')}")
        print(f"Completion token budget: {runtime_cfg.get('completion_token_budget')}")
        print(f"Retry token budget:      {runtime_cfg.get('retry_token_budget')}")
        print(f"Max retries:             {runtime_cfg.get('max_retries')} ({runtime_cfg.get('rewrite_max_retries_source')})")
        print(f"LLM_MAX_RETRIES (ignored by rewrite_pipeline): {runtime_cfg.get('llm_max_retries_not_used_by_rewrite_pipeline')}")
        print(f"Deployment:              {runtime_cfg.get('deployment')}")
        print(f"Model:                   {runtime_cfg.get('model')}")
        print(f"Request max_tokens default: {runtime_cfg.get('request_max_tokens_default')}")
        print("=============================================")
        if not report.get("healthy"):
            print("Rewrite Health: LLM verification FAILED — generation will be blocked when REWRITE_REQUIRE_LLM=true")
        else:
            print("Rewrite Health: LLM verification PASSED")
    except Exception as exc:
        print(f"Rewrite Health: LLM verification error: {exc}")

    # MiniLM is optional. In Docker, default to the fast TF-IDF fallback so the
    # optimizer does not stall while loading or downloading Hugging Face weights.
    if SEMANTIC_MODEL_ENABLED:
        try:
            model = await asyncio.to_thread(
                _load_sentence_transformer,
                not SEMANTIC_MODEL_ALLOW_DOWNLOAD,
            )
            if model is None:
                print("MiniLM preload unavailable in main optimizer process; semantic analysis will use fallback matching")
            else:
                print("MiniLM preload complete in main optimizer process")
        except Exception as exc:
            print(f"MiniLM preload skipped in main optimizer process: {exc}")
    else:
        print("MiniLM semantic model disabled; document optimizer will use fast TF-IDF fallback")

    global analysis_executor
    if not USE_PROCESS_POOL:
        analysis_executor = None
        return
    try:
        # Worker processes have separate memory, so each worker initializes its
        # own model once from the already-downloaded local cache.
        analysis_executor = ProcessPoolExecutor(
            max_workers=ANALYSIS_WORKERS,
            initializer=_initialize_analysis_worker,
        )
        warmed_pids = await _warm_analysis_pool(analysis_executor, ANALYSIS_WORKERS)
        print(
            "MiniLM preload complete across "
            f"{len(warmed_pids)}/{ANALYSIS_WORKERS} analysis workers: {sorted(warmed_pids)}"
        )
    except Exception as exc:
        print(f"MiniLM preload skipped: {exc}")


@app.on_event("shutdown")
async def shutdown_analysis_workers() -> None:
    global analysis_executor
    if analysis_executor is None:
        return
    analysis_executor.shutdown(wait=False, cancel_futures=True)
    analysis_executor = None


class LLMConfigPayload(BaseModel):
    api_base_url: str = Field(default="")
    api_key: str = Field(default="")
    model: str = Field(default="")
    temperature: float | None = Field(default=0.2, ge=0.0, le=2.0)


class LLMReviewRequest(BaseModel):
    issue: dict[str, Any]
    llm_config: LLMConfigPayload


class ApplyChecklistRequest(BaseModel):
    run_id: str
    selected_issues: list[dict[str, Any]] = Field(default_factory=list)
    use_llm_rewrites: bool | None = True


class SelectedReportRequest(BaseModel):
    selected_issues: list[dict[str, Any]] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    return Response(status_code=204)


@app.get("/", include_in_schema=False)
def root():
    return RedirectResponse("static/index.html")


@app.get("/rewrite-workspace", include_in_schema=False)
def rewrite_workspace_page():
    return RedirectResponse("static/rewrite_workspace.html")


def _initialize_analysis_worker() -> None:
    """Load the semantic model from local cache once per worker process."""
    if SEMANTIC_MODEL_ENABLED:
        _load_sentence_transformer(local_files_only=not SEMANTIC_MODEL_ALLOW_DOWNLOAD)


def _warm_analysis_worker() -> int:
    """No-op task used to force worker startup and initializer execution."""
    return os.getpid()


async def _warm_analysis_pool(executor: ProcessPoolExecutor, worker_target: int) -> set[int]:
    """Collect unique worker PIDs so every analysis process is started eagerly."""
    loop = asyncio.get_running_loop()
    warmed_pids: set[int] = set()
    attempts = 0
    max_attempts = max(worker_target * 4, 4)

    while len(warmed_pids) < worker_target and attempts < max_attempts:
        remaining = worker_target - len(warmed_pids)
        warmups = [
            loop.run_in_executor(executor, _warm_analysis_worker)
            for _ in range(remaining)
        ]
        results = await asyncio.gather(*warmups, return_exceptions=True)
        attempts += len(warmups)
        for result in results:
            if isinstance(result, Exception):
                continue
            warmed_pids.add(result)

    return warmed_pids


@app.get("/llm/capabilities")
def optimizer_llm_capabilities():
    return JSONResponse(llm_capabilities())


@app.get("/llm/default-config")
def optimizer_llm_default_config():
    defaults = _server_llm_default_config()
    configured = bool(defaults.get("api_key"))
    return JSONResponse(
        {
            "api_base_url": defaults.get("api_base_url", ""),
            "model": defaults.get("model", "") or defaults.get("display_model", ""),
            "temperature": defaults.get("temperature", 0.2),
            "api_key_configured": configured,
            "configured": configured,
            "source": "system-settings" if configured else "",
            "message": (
                None
                if configured
                else "LLM is not configured. A super admin must set up LLM configuration in Settings."
            ),
        }
    )


@app.post("/llm/test-config")
async def test_llm_configuration(request: LLMConfigPayload):
    """Test LLM configuration by making a simple health check request."""
    try:
        from llm_integration import _chat_completions_endpoint, _post_json, _request_headers, _is_azure_openai_endpoint
        
        resolved = _resolve_llm_config(request)
        api_base_url = str(resolved.get("api_base_url", "")).strip()
        api_key = str(resolved.get("api_key", "")).strip()
        model = str(resolved.get("model", "")).strip()
        
        if not api_base_url or not api_key or not model:
            raise ValueError("api_base_url, api_key, and model are required")
        
        endpoint = _chat_completions_endpoint(api_base_url)
        headers = _request_headers(endpoint, api_key)
        payload = {
            "messages": [
                {
                    "role": "user",
                    "content": "Say 'OK' in one word.",
                }
            ],
        }
        if not _is_azure_openai_endpoint(endpoint):
            payload["model"] = model
        
        response = await __import__("asyncio").to_thread(
            _post_json, endpoint, headers, payload
        )
        
        return JSONResponse({
            "status": "success",
            "endpoint": endpoint,
            "model": model,
            "message": "LLM configuration is valid",
            "response_keys": list(response.keys()),
        })
    except LLMReviewError as exc:
        return JSONResponse(
            {"status": "error", "message": str(exc)},
            status_code=400
        )
    except Exception as exc:
        return JSONResponse(
            {"status": "error", "message": str(exc)},
            status_code=500
        )


@app.post("/analyze")
async def analyze_document(file: UploadFile = File(...)):
    filename = file.filename or ""
    suffix = Path(filename).suffix.lower()
    if suffix not in {".docx", ".pdf"}:
        raise HTTPException(status_code=400, detail="Upload one .docx or .pdf file.")

    run_id = uuid.uuid4().hex[:10]
    run_dir = REPORT_DIR / run_id
    upload_path = UPLOAD_DIR / f"{run_id}{suffix}"
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

    bytes_written = 0
    with upload_path.open("wb") as output:
        while chunk := file.file.read(1024 * 1024):
            bytes_written += len(chunk)
            if bytes_written > MAX_FILE_SIZE_BYTES:
                output.close()
                upload_path.unlink(missing_ok=True)
                raise HTTPException(status_code=400, detail="File exceeds the 100 MB limit.")
            output.write(chunk)

    try:
        async with _get_analysis_stream_lock():
            _validate_uploaded_file(upload_path, suffix)
            loop = asyncio.get_running_loop()
            located_text = await _run_analysis_stage(loop, _read_document_for_analysis, upload_path)
            issues = await _run_analysis_stage(loop, analyze_text, located_text)
            issues, report, page_count, total_lines = await _run_analysis_stage(
                loop,
                _finalize_document_analysis,
                upload_path,
                run_dir,
                filename,
                located_text,
                issues,
            )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Document optimization failed: {exc}") from exc

    return JSONResponse(_build_analysis_response(run_id, filename, located_text, issues, report, page_count, total_lines))


@app.post("/analyze/stream")
async def analyze_document_stream(file: UploadFile = File(...)):
    filename = file.filename or ""
    suffix = Path(filename).suffix.lower()
    if suffix not in {".docx", ".pdf"}:
        raise HTTPException(status_code=400, detail="Upload one .docx or .pdf file.")

    run_id = uuid.uuid4().hex[:10]
    run_dir = REPORT_DIR / run_id
    upload_path = UPLOAD_DIR / f"{run_id}{suffix}"
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

    bytes_written = 0
    with upload_path.open("wb") as output:
        while chunk := file.file.read(1024 * 1024):
            bytes_written += len(chunk)
            if bytes_written > MAX_FILE_SIZE_BYTES:
                output.close()
                upload_path.unlink(missing_ok=True)
                raise HTTPException(status_code=400, detail="File exceeds the 100 MB limit.")
            output.write(chunk)

    try:
        _validate_uploaded_file(upload_path, suffix)
    except ValueError as exc:
        upload_path.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    async def event_stream():
        loop = asyncio.get_running_loop()

        def emit(event_type: str, **payload: Any) -> str:
            body = {"type": event_type, **payload}
            return json.dumps(body, ensure_ascii=True) + "\n"

        try:
            yield emit("progress", phase="upload_complete", message="Upload complete", progress=25)
            lock = _get_analysis_stream_lock()
            if lock.locked():
                yield emit(
                    "progress",
                    phase="analysis_queued",
                    message="Waiting for the shared MiniLM analysis model",
                    progress=26,
                )
            async with lock:
                async for event in _stream_locked_analysis_body(emit, loop, upload_path, run_dir, filename):
                    yield event
        except Exception as exc:
            yield emit("error", detail=f"Document optimization failed: {exc}")

    return StreamingResponse(event_stream(), media_type="application/x-ndjson")


def _get_analysis_stream_lock() -> asyncio.Lock:
    global analysis_stream_lock
    if analysis_stream_lock is None:
        analysis_stream_lock = asyncio.Lock()
    return analysis_stream_lock


async def _stream_locked_analysis_body(emit, loop, upload_path: Path, run_dir: Path, filename: str):
    read_task = asyncio.create_task(_run_analysis_stage(loop, _read_document_for_analysis, upload_path))
    read_tick = 0
    while not read_task.done():
        yield emit(
            "progress",
            phase="document_reading",
            message="Extracting text, tables, and layout signals",
            progress=min(44, 28 + read_tick),
        )
        read_tick += 1
        await asyncio.sleep(8)
    located_text = read_task.result()
    yield emit(
        "progress",
        phase="document_loaded",
        message=f"Text extracted from {len(located_text)} paragraphs",
        progress=45,
        paragraph_count=len(located_text),
    )
    yield emit(
        "progress",
        phase="content_analysis_started",
        message="Checking extracted text for structure, repetition, and optimization issues",
        progress=50,
        paragraph_count=len(located_text),
    )
    if analysis_executor is None:
        progress_queue: queue.Queue[dict[str, Any]] = queue.Queue()

        def report_analysis_progress(event: dict[str, Any]) -> None:
            progress_queue.put(event)

        analysis_task = asyncio.create_task(_run_text_analysis(located_text, report_analysis_progress))
        while not analysis_task.done():
            while True:
                try:
                    event = progress_queue.get_nowait()
                except queue.Empty:
                    break
                yield emit("progress", **_stream_progress_event(event))
            await asyncio.sleep(0.15)
        while True:
            try:
                event = progress_queue.get_nowait()
            except queue.Empty:
                break
            yield emit("progress", **_stream_progress_event(event))
        issues = analysis_task.result()
    else:
        issues = await _run_analysis_stage(loop, analyze_text, located_text)
    yield emit(
        "progress",
        phase="issues_detected",
        message="Finding optimization issues",
        progress=72,
        issue_count=len(issues),
    )
    finalize_task = asyncio.create_task(
        _run_analysis_stage(
            loop,
            _finalize_document_analysis,
            upload_path,
            run_dir,
            filename,
            located_text,
            issues,
        )
    )
    finalize_tick = 0
    while not finalize_task.done():
        yield emit(
            "progress",
            phase="report_generating",
            message="Generating report output",
            progress=min(91, 78 + finalize_tick),
        )
        finalize_tick += 1
        await asyncio.sleep(8)
    issues, report, page_count, total_lines = finalize_task.result()
    yield emit(
        "progress",
        phase="report_generated",
        message="Generating report output",
        progress=92,
        issue_count=report["issue_count"],
    )
    payload = _build_analysis_response(run_id=run_dir.name, filename=filename, located_text=located_text, issues=issues, report=report, page_count=page_count, total_lines=total_lines)
    yield emit("result", progress=100, data=payload)


async def _run_analysis_stage(loop: asyncio.AbstractEventLoop, func, *args):
    if analysis_executor is not None:
        return await loop.run_in_executor(analysis_executor, func, *args)
    if func is analyze_text and SEMANTIC_MODEL_ENABLED:
        return await _run_text_analysis(*args)
    return await asyncio.to_thread(func, *args)


async def _run_text_analysis(*args):
    global analysis_model_lock
    if analysis_model_lock is None:
        analysis_model_lock = asyncio.Lock()
    async with analysis_model_lock:
        return await asyncio.to_thread(analyze_text, *args)


def _stream_progress_event(event: dict[str, Any]) -> dict[str, Any]:
    phase = str(event.get("phase", "") or "analysis_progress")
    image_current = int(event.get("image_current", 0) or 0)
    image_total = int(event.get("image_total", 0) or 0)
    progress = 58
    if phase == "image_analysis_started":
        progress = 54
    elif phase == "image_crop_analysis" and image_total > 0:
        progress = min(68, 54 + round((image_current / max(1, image_total)) * 14))
    elif phase == "image_layout_analysis":
        progress = 69
    elif phase == "image_analysis_complete":
        progress = 70

    payload = {
        "phase": phase,
        "message": str(event.get("message", "") or "Analysing document content"),
        "progress": progress,
    }
    for key in ("image_current", "image_total", "page_number", "image_order"):
        if key in event:
            payload[key] = event[key]
    return payload


def _validate_uploaded_file(upload_path: Path, suffix: str) -> None:
    if not upload_path.exists():
        raise ValueError(f"Uploaded file was not saved: {upload_path}")
    size = upload_path.stat().st_size
    if size <= 0:
        raise ValueError("Uploaded file is empty.")
    if suffix == ".docx":
        if not zipfile.is_zipfile(upload_path):
            raise ValueError(
                "Uploaded file is not a valid DOCX package. "
                "Ensure the original .docx is used (not a PDF or HTML preview)."
            )
    elif suffix == ".pdf":
        with upload_path.open("rb") as handle:
            header = handle.read(5)
        if not header.startswith(b"%PDF-"):
            raise ValueError("Uploaded file is not a valid PDF.")


def _read_document_for_analysis(upload_path: Path) -> list[dict[str, Any]]:
    return _read_document_for_conversion(upload_path)


def _read_document_for_conversion(upload_path: Path) -> list[dict[str, Any]]:
    evidence_dir = EVIDENCE_DIR / upload_path.stem
    try:
        return read_document(upload_path, evidence_dir=evidence_dir)
    except TypeError:
        return read_document(upload_path)


def _finalize_document_analysis(
    upload_path: Path,
    run_dir: Path,
    filename: str,
    located_text: list[dict[str, Any]],
    issues: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, Any], int, int]:
    issues = _backfill_image_solution_images(issues)
    issues = _attach_issue_context(located_text, issues)
    issues = _attach_issue_evidence_urls(issues)
    for issue in issues:
        if str(issue.get("issue_type", "") or "") in {"verbosity_wordiness", "over_explanation"}:
            issue["severity"] = "Very High"
            issue["category_title"] = "Verbosity / wordiness"
    page_count = document_page_count(upload_path, located_text)
    if located_text:
        located_max = max(int(entry.get("page_number", 0) or 0) for entry in located_text)
        page_count = max(page_count, located_max)
    total_lines = _line_count(located_text)
    report = generate_reports(
        issues,
        run_dir,
        metadata={
            "filename": filename,
            "page_count": page_count,
            "paragraph_count": len(located_text),
            "total_lines": total_lines,
        },
    )
    return issues, report, page_count, total_lines


def _development_session_enabled() -> bool:
    if _is_development_session_mode is None or _get_platform_settings is None:
        return str(os.getenv("DEVELOPMENT_SESSION_MODE", "")).strip().lower() in {"1", "true", "yes", "on"}
    return _is_development_session_mode(_get_platform_settings())


def _register_development_session(
    *,
    run_id: str,
    filename: str,
    upload_path: Path,
    located_text: list[dict[str, Any]],
    issues: list[dict[str, Any]],
    checklist: list[dict[str, Any]],
) -> dict[str, Any] | None:
    if not _development_session_enabled():
        return None
    session = DEV_SESSION_STORE.create_from_analysis(
        run_id=run_id,
        filename=filename,
        upload_path=upload_path,
        located_text=located_text,
        issues=issues,
        checklist=checklist,
    )
    return {
        "session_id": session.session_id,
        "development_session_mode": True,
        "message": "Development Session Mode",
    }


def _build_analysis_response(
    run_id: str,
    filename: str,
    located_text: list[dict[str, Any]],
    issues: list[dict[str, Any]],
    report: dict[str, Any],
    page_count: int,
    total_lines: int,
) -> dict[str, Any]:
    dev_session = _register_development_session(
        run_id=run_id,
        filename=filename,
        upload_path=_uploaded_document_path(run_id),
        located_text=located_text,
        issues=issues,
        checklist=_build_checklist(issues),
    )
    response = {
        "server_build": "stream-progress-1",
        "run_id": run_id,
        "filename": filename,
        "paragraph_count": len(located_text),
        "page_count": page_count,
        "issue_count": report["issue_count"],
        "issue_counts": report["issue_counts"],
        "summary_metrics": _summary_metrics(
            located_text,
            issues,
            page_count,
            total_lines,
        ),
        "analysis_scope": {
            "mode": "independent_rule_and_similarity_analysis",
            "page_filter": "all_pages",
            "content_pages_analyzed": sorted(
                {
                    int(entry.get("page_number", 1) or 1)
                    for entry in located_text
                    if int(entry.get("page_number", 1) or 1) > 0
                }
            ),
            "issue_types": sorted({issue.get("issue_type", "") for issue in issues if issue.get("issue_type")}),
            "llm_rewrite_mode": "final_solution_with_issue_metrics_and_optimization_score",
        },
        "severity_counts": _severity_counts(issues),
        "checklist": _build_checklist(issues),
        "issues": issues,
        "json_url": f"/optimizer/report/{run_id}/json",
        "html_url": f"/optimizer/report/{run_id}/html",
        "analyzed_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
    }
    if dev_session:
        response["development_session"] = dev_session
        response["session_id"] = dev_session["session_id"]
    return response


def _attach_issue_evidence_urls(issues: list[dict[str, Any]]) -> list[dict[str, Any]]:
    for issue in issues:
        for image_key in ("evidence_images", "solution_images"):
            image_list = issue.get(image_key) or []
            if isinstance(image_list, list):
                for image in image_list:
                    if not isinstance(image, dict):
                        continue
                    raw_path = str(image.get("path", "") or "").strip()
                    if raw_path:
                        image["url"] = _evidence_url_from_path(raw_path)
        duplicate = issue.get("duplicate_of")
        if isinstance(duplicate, dict):
            duplicate_images = duplicate.get("evidence_images") or []
            for image in duplicate_images:
                if not isinstance(image, dict):
                    continue
                raw_path = str(image.get("path", "") or "").strip()
                if raw_path:
                    image["url"] = _evidence_url_from_path(raw_path)
    return issues


def _backfill_image_solution_images(issues: list[dict[str, Any]]) -> list[dict[str, Any]]:
    for issue in issues:
        if str(issue.get("issue_type", "") or "") != "image_detection":
            continue
        solution_images = issue.get("solution_images")

        evidence_images = issue.get("evidence_images") or []
        if not isinstance(evidence_images, list):
            continue

        kind = str(issue.get("image_issue_kind", "") or "").strip().lower()
        if kind == "side_by_side":
            if isinstance(solution_images, list) and solution_images:
                continue
            image_paths = [
                str(image.get("path", "") or "").strip()
                for image in evidence_images
                if isinstance(image, dict) and str(image.get("path", "") or "").strip()
            ]
            if len(image_paths) >= 2:
                built_solutions: list[dict[str, Any]] = []
                merge_paths = image_paths[:3]
                first_path = Path(image_paths[0]).resolve()
                solution_path = first_path.parent / (
                    f"side-by-side-p{int(issue.get('page_number', 0) or 0)}"
                    f"-para{int(issue.get('paragraph_number', 0) or 0)}.png"
                )
                cropped_paths = [cropped_image_path_for_merge(path) for path in merge_paths]
                built = build_side_by_side_solution(cropped_paths, solution_path, max_images=len(merge_paths))
                if built:
                    built["caption"] = "Cropped side-by-side solution"
                    built["image_count"] = len(merge_paths)
                    built_solutions.append(built)
                if built_solutions:
                    issue["solution_images"] = built_solutions
        elif kind == "crop":
            first_image = next(
                (
                    image for image in evidence_images
                    if isinstance(image, dict) and str(image.get("path", "") or "").strip()
                ),
                None,
            )
            if first_image is not None:
                cropped = detect_blank_workspace_solution_with_fallback(str(first_image.get("path", "") or "").strip())
                if cropped:
                    issue["solution_images"] = [cropped]
                    issue["removed_fraction"] = float(cropped.get("removed_fraction", 0.0) or 0.0)
                    issue["crop_right"] = int(cropped.get("crop_right", 0) or 0)
                    issue["crop_bottom"] = int(cropped.get("crop_bottom", 0) or 0)
    return issues


def _evidence_url_from_path(raw_path: str) -> str:
    try:
        path = Path(raw_path).resolve()
        relative = path.relative_to(EVIDENCE_DIR.resolve())
        return "/optimizer/evidence/" + "/".join(relative.parts)
    except Exception:
        return ""


@app.post("/llm/review")
async def analyze_issue_with_llm(request: LLMReviewRequest):
    try:
        llm_config = _require_server_llm_config()
        review = await generate_llm_review(request.issue, llm_config)
    except LLMReviewError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"LLM review failed: {exc}") from exc

    return JSONResponse(review)


@app.post("/apply")
async def apply_selected_issues(request: ApplyChecklistRequest):
    run_id = _validate_run_id(request.run_id)
    selected_issues = list(request.selected_issues or [])
    if not selected_issues:
        raise HTTPException(status_code=400, detail="Select at least one issue to fix.")

    source_path = _uploaded_document_path(run_id)
    if source_path.suffix.lower() not in {".docx", ".pdf"}:
        raise HTTPException(
            status_code=400,
            detail="Selected issue fixing currently generates improved DOCX files from DOCX or PDF uploads.",
        )

    try:
        apply_source_path = _source_docx_for_apply(source_path, run_id)
        preserve_source_layout = source_path.suffix.lower() == ".pdf"
        prepared_issues, preparation_details = await _prepare_selected_issues_for_apply(
            selected_issues,
            use_llm=bool(request.use_llm_rewrites),
        )
        if not prepared_issues:
            return JSONResponse(
                {
                    "run_id": run_id,
                    "applied_count": 0,
                    "skipped_count": len(preparation_details),
                    "llm_rewrite_count": 0,
                    "download_url": "",
                    "filename": "",
                    "details": preparation_details,
                    "warning": "No selected issues produced a usable LLM rewrite.",
                },
                status_code=200,
            )
        output_path, summary = await asyncio.to_thread(
            _apply_docx_optimizations,
            apply_source_path,
            run_id,
            prepared_issues,
            preserve_source_layout,
        )
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Could not generate improved document: {exc}") from exc

    return JSONResponse(
        {
            "run_id": run_id,
            "applied_count": summary.get("applied_count", 0),
            "skipped_count": summary.get("skipped_count", 0) + len(preparation_details),
            "llm_rewrite_count": summary.get("llm_rewrite_count", 0),
            "image_optimization_count": summary.get("image_optimization_count", 0),
            "download_url": f"/optimizer/optimized/{run_id}/docx",
            "preview_url": f"/optimizer/optimized/{run_id}/preview",
            "filename": output_path.name,
            "details": preparation_details + summary.get("details", []),
        }
    )


@app.get("/optimized/{run_id}/docx")
def download_optimized_docx(run_id: str):
    run_id = _validate_run_id(run_id)
    path = REPORT_DIR / run_id / "optimized.docx"
    if not path.exists():
        raise HTTPException(status_code=404, detail="Improved document not found.")
    return FileResponse(
        path,
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        filename=f"document-optimizer-improved-{run_id}.docx",
    )


@app.get("/optimized/{run_id}/preview")
def preview_optimized_docx(run_id: str):
    run_id = _validate_run_id(run_id)
    path = REPORT_DIR / run_id / "optimized.docx"
    if not path.exists():
        raise HTTPException(status_code=404, detail="Improved document not found.")
    try:
        blocks = _docx_preview_blocks(path)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Could not render improved document preview: {exc}") from exc
    return JSONResponse(
        {
            "run_id": run_id,
            "filename": f"document-optimizer-improved-{run_id}.docx",
            "blocks": blocks,
        }
    )


@app.get("/report/{run_id}/json")
def download_json(run_id: str):
    return _report_response(run_id, "report.json", "application/json")


@app.get("/report/{run_id}/html")
def download_html(run_id: str):
    return _report_response(run_id, "report.html", "text/html")


@app.post("/report/{run_id}/selected/html", response_class=HTMLResponse)
def download_selected_html(run_id: str, request: SelectedReportRequest):
    run_id = _validate_run_id(run_id)
    selected_issues = list(request.selected_issues or [])
    if not selected_issues:
        raise HTTPException(status_code=400, detail="Select at least one issue for the report.")
    metadata = dict(request.metadata or {})
    metadata["selected_count"] = len(selected_issues)
    html_content = build_report_html(selected_issues, metadata)
    return HTMLResponse(
        html_content,
        headers={
            "Content-Disposition": f'attachment; filename="selected-report-{run_id}.html"',
        },
    )


@app.get("/report/{run_id}/view", response_class=HTMLResponse)
def view_html(run_id: str):
    path = _report_path(run_id, "report.html")
    return HTMLResponse(path.read_text(encoding="utf-8"))


def _report_response(run_id: str, filename: str, media_type: str) -> FileResponse:
    path = _report_path(run_id, filename)
    return FileResponse(path, media_type=media_type, filename=filename)


def _validate_run_id(run_id: str) -> str:
    run_id = str(run_id or "").strip()
    if not run_id.replace("-", "").replace("_", "").isalnum():
        raise HTTPException(status_code=400, detail="Invalid report id.")
    return run_id


def _uploaded_document_path(run_id: str) -> Path:
    run_id = _validate_run_id(run_id)
    candidates = sorted(UPLOAD_DIR.glob(f"{run_id}.*"))
    if not candidates:
        raise HTTPException(status_code=404, detail="Uploaded document not found.")
    return candidates[0]


def _source_docx_for_apply(source_path: Path, run_id: str) -> Path:
    if source_path.suffix.lower() == ".docx":
        return source_path
    if source_path.suffix.lower() != ".pdf":
        raise HTTPException(
            status_code=400,
            detail="Selected issue fixing currently generates improved DOCX files from DOCX or PDF uploads.",
        )

    run_dir = REPORT_DIR / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    staged_path = run_dir / "pdf-source.docx"
    high_fidelity_path = run_dir / "pdf-source-high-fidelity.docx"
    # Reuse a fresh conversion — avoid re-running Word/pdf2docx on every session start.
    if (
        high_fidelity_path.is_file()
        and high_fidelity_path.stat().st_size > 0
        and high_fidelity_path.stat().st_mtime >= source_path.stat().st_mtime
    ):
        logger.info("Reusing cached PDF→DOCX for run %s (%s bytes)", run_id, high_fidelity_path.stat().st_size)
        return high_fidelity_path
    if _convert_pdf_to_docx_high_fidelity(source_path, high_fidelity_path):
        return high_fidelity_path
    located_blocks = _read_document_for_conversion(source_path)
    _build_docx_from_pdf_blocks(located_blocks, staged_path)
    return staged_path


def _score_converted_docx(docx_path: Path) -> int:
    """Higher score means better structural fidelity (tables + paragraphs)."""
    try:
        from docx import Document

        document = Document(str(docx_path))
        tables = len(document.tables)
        paragraphs = sum(1 for paragraph in document.paragraphs if str(paragraph.text or "").strip())
        return tables * 200 + paragraphs
    except Exception:
        return -1


def _convert_pdf_to_docx_pdf2docx(source_path: Path, output_path: Path) -> bool:
    try:
        from pdf2docx import Converter
    except Exception:
        return False

    output_path.parent.mkdir(parents=True, exist_ok=True)
    temp_output = output_path.with_name(f"{output_path.stem}-pdf2docx-{uuid.uuid4().hex[:8]}.docx")
    converter = None
    previous_logging_disable_level = logging.root.manager.disable
    try:
        converter = Converter(str(source_path))
        logging.disable(logging.CRITICAL)
        with open(os.devnull, "w") as devnull:
            with contextlib.redirect_stdout(devnull), contextlib.redirect_stderr(devnull):
                converter.convert(str(temp_output), start=0, end=None)
    except Exception:
        temp_output.unlink(missing_ok=True)
        return False
    finally:
        logging.disable(previous_logging_disable_level)
        if converter is not None:
            with contextlib.suppress(Exception):
                converter.close()

    if not temp_output.is_file() or temp_output.stat().st_size <= 0:
        temp_output.unlink(missing_ok=True)
        return False
    temp_output.replace(output_path)
    return True


def _convert_pdf_to_docx_high_fidelity(source_path: Path, output_path: Path) -> bool:
    """Convert PDF to DOCX. Prefer pdf2docx (fast); Word only if pdf2docx fails.

    Previously ran BOTH converters and picked the best — Word PDF→DOCX on large
    SOPs routinely took many minutes and blocked opening the interactive workspace.
    """
    output_path.parent.mkdir(parents=True, exist_ok=True)
    started = time.perf_counter()
    if _convert_pdf_to_docx_pdf2docx(source_path, output_path):
        logger.info(
            "PDF→DOCX via pdf2docx finished in %.1fs (%s bytes)",
            time.perf_counter() - started,
            output_path.stat().st_size if output_path.is_file() else 0,
        )
        return output_path.is_file() and output_path.stat().st_size > 0

    if sys.platform == "win32":
        logger.info("pdf2docx failed for %s; falling back to Word COM", source_path.name)
        if _convert_pdf_to_docx_via_word(source_path, output_path):
            logger.info(
                "PDF→DOCX via Word finished in %.1fs (%s bytes)",
                time.perf_counter() - started,
                output_path.stat().st_size if output_path.is_file() else 0,
            )
            return output_path.is_file() and output_path.stat().st_size > 0
    return False


def _convert_pdf_to_docx_via_word(source_path: Path, output_path: Path) -> bool:
    """Convert PDF->DOCX using Microsoft Word (Windows only).

    This tends to preserve tables/spacing better than generic converters.
    Returns True when conversion succeeds.
    """
    if sys.platform != "win32":
        return False
    try:
        import win32com.client  # type: ignore
    except Exception:
        return False

    output_path.parent.mkdir(parents=True, exist_ok=True)
    temp_output = output_path.with_name(f"{output_path.stem}-word-{uuid.uuid4().hex[:8]}.docx")

    word = None
    doc = None
    try:
        word = win32com.client.Dispatch("Word.Application")
        word.Visible = False
        word.DisplayAlerts = 0
        # Open the PDF and save as DOCX.
        doc = word.Documents.Open(str(source_path), ReadOnly=True)
        # 16 = wdFormatDocumentDefault (.docx)
        doc.SaveAs(str(temp_output), FileFormat=16)
    except Exception:
        with contextlib.suppress(Exception):
            if temp_output.exists():
                temp_output.unlink()
        return False
    finally:
        with contextlib.suppress(Exception):
            if doc is not None:
                doc.Close(False)
        with contextlib.suppress(Exception):
            if word is not None:
                word.Quit()

    if not temp_output.is_file() or temp_output.stat().st_size <= 0:
        temp_output.unlink(missing_ok=True)
        return False
    temp_output.replace(output_path)
    return True


def _build_docx_from_pdf_blocks(located_blocks: list[dict[str, Any]], output_path: Path) -> Path:
    from docx import Document
    from docx.shared import Inches, Pt

    document = Document()
    section = document.sections[0]
    section.top_margin = Inches(0.65)
    section.bottom_margin = Inches(0.65)
    section.left_margin = Inches(0.7)
    section.right_margin = Inches(0.7)

    last_page = 1
    content_added = False
    for block in sorted(
        located_blocks,
        key=lambda item: (
            int(item.get("page_number", 1) or 1),
            int(item.get("paragraph_number", 0) or 0),
            float(item.get("top", 0.0) or 0.0),
        ),
    ):
        page_number = max(1, int(block.get("page_number", 1) or 1))
        if content_added and page_number > last_page:
            document.add_page_break()
        last_page = page_number

        if str(block.get("block_type", "") or "") == "image":
            image_path = Path(str(block.get("image_path", "") or ""))
            if image_path.is_file():
                paragraph = document.add_paragraph()
                _normalize_image_paragraph_layout(paragraph)
                try:
                    width_inches = _pdf_image_width_inches(block)
                    paragraph.add_run().add_picture(str(image_path), width=Inches(width_inches))
                except Exception:
                    paragraph.add_run(str(block.get("image_caption", "") or "[Image]"))
                content_added = True
            continue

        text = str(block.get("text", "") or "").strip()
        if not text:
            continue

        paragraph = document.add_paragraph()
        if bool(block.get("is_heading")) or _pdf_block_looks_like_heading(block):
            try:
                paragraph.style = "Heading 2"
            except Exception:
                pass
        paragraph.alignment = _pdf_paragraph_alignment(block)
        paragraph_format = paragraph.paragraph_format
        paragraph_format.space_before = Pt(_bounded_pdf_spacing(block.get("gap_before", 0.0), default=0.0))
        paragraph_format.space_after = Pt(4)
        paragraph_format.line_spacing = 1.0
        run = paragraph.add_run(text)
        font_size = _pdf_font_size_points(block)
        if font_size:
            run.font.size = Pt(font_size)
        content_added = True

    if not content_added:
        document.add_paragraph("No extractable PDF content was found.")

    document.save(str(output_path))
    return output_path


def _pdf_image_width_inches(block: dict[str, Any]) -> float:
    width_points = float(block.get("image_width", 0.0) or 0.0)
    if width_points <= 0:
        return STANDARD_DOCX_IMAGE_WIDTH_INCHES
    return max(2.0, min(STANDARD_DOCX_IMAGE_WIDTH_INCHES, width_points / 72.0))


def _pdf_font_size_points(block: dict[str, Any]) -> float:
    font_size = float(block.get("font_size", 0.0) or 0.0)
    if font_size <= 0:
        return 10.5
    return max(8.0, min(16.0, font_size))


def _bounded_pdf_spacing(value: Any, *, default: float) -> float:
    try:
        spacing = float(value or 0.0)
    except Exception:
        return default
    if spacing <= 0:
        return default
    return max(0.0, min(10.0, spacing / 2.0))


def _pdf_paragraph_alignment(block: dict[str, Any]):
    from docx.enum.text import WD_ALIGN_PARAGRAPH

    x0 = float(block.get("x0", 0.0) or 0.0)
    x1 = float(block.get("x1", 0.0) or 0.0)
    width = max(0.0, x1 - x0)
    if width > 0 and x0 > 120 and width < 360:
        return WD_ALIGN_PARAGRAPH.CENTER
    return WD_ALIGN_PARAGRAPH.LEFT


def _pdf_block_looks_like_heading(block: dict[str, Any]) -> bool:
    text = str(block.get("text", "") or "").strip()
    if not text:
        return False
    if len(text) <= 120 and re.match(r"^(?:section\s+)?\d+(?:\.\d+)*[\s:.-]+", text, flags=re.IGNORECASE):
        return True
    font_size = float(block.get("font_size", 0.0) or 0.0)
    return font_size >= 13.0 and len(text) <= 140


def _report_path(run_id: str, filename: str) -> Path:
    run_id = _validate_run_id(run_id)
    path = REPORT_DIR / run_id / filename
    if not path.exists():
        raise HTTPException(status_code=404, detail="Report not found.")
    return path


def _docx_preview_blocks(path: Path) -> list[dict[str, Any]]:
    from docx import Document

    document = Document(str(path))
    blocks: list[dict[str, Any]] = []
    for paragraph in document.paragraphs:
        text = str(paragraph.text or "").strip()
        if not text:
            continue
        style_name = ""
        try:
            style_name = str(paragraph.style.name or "")
        except Exception:
            style_name = ""
        blocks.append(
            {
                "type": "heading" if style_name.lower().startswith("heading") else "paragraph",
                "text": text,
                "style": style_name,
            }
        )

    for table in document.tables:
        rows: list[list[str]] = []
        for row in table.rows:
            cells = [" ".join(str(cell.text or "").split()) for cell in row.cells]
            if any(cells):
                rows.append(cells)
        if rows:
            blocks.append({"type": "table", "rows": rows})

    return blocks


LLM_TEXT_REWRITE_TYPES = {
    "semantic_redundancy",
    "low_information_density",
    "verbosity_wordiness",
    "structural_misfit",
    "section_level_duplication",
    "merge_content",
    "over_explanation",
    "irrelevant_content",
    "repeated_definitions",
    "flow_breaks",
    "passive_voice_overuse",
}

DOCUMENT_APPLY_ISSUE_TYPES = LLM_TEXT_REWRITE_TYPES | {"image_detection"}


def _determine_external_evidence_required(issue: dict[str, Any]) -> bool:
    """Check if the issue text contains clinical, medical, or regulatory keywords requiring external RAG evidence."""
    text = str(issue.get("original_text", "") or issue.get("evidence_text", "") or "").lower()
    keywords = {
        "clinical", "trial", "study", "patient", "safety", "adverse", "protocol", 
        "treatment", "efficacy", "evidence", "regulation", "standard", "guideline", 
        "pubmed", "cfr", "fda", "cgmp", "ich", "compliance", "specification", "pharmacovigilance"
    }
    return any(kw in text for kw in keywords)


async def _prepare_selected_issues_for_apply(
    selected_issues: list[dict[str, Any]],
    *,
    use_llm: bool,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    llm_config: dict[str, Any] | None = None
    prepared: list[dict[str, Any]] = []
    details: list[dict[str, Any]] = []

    for issue in selected_issues:
        copied = dict(issue or {})
        issue_type = str(copied.get("issue_type", "") or "").strip()
        if issue_type not in DOCUMENT_APPLY_ISSUE_TYPES:
            raise HTTPException(
                status_code=400,
                detail=f"Selected issue '{issue_type or 'unknown'}' is not enabled for document generation.",
            )

        if issue_type == "image_detection":
            if not _image_issue_has_solution(copied):
                raise HTTPException(
                    status_code=422,
                    detail="Selected image optimization issue does not include a generated solution image. Re-analyze the document and retry.",
                )
            copied["apply_method"] = "image_optimization"
            prepared.append(copied)
            continue

        existing_rewrite = _extract_existing_issue_rewrite(copied)
        if existing_rewrite:
            copied["rewritten_text"] = existing_rewrite
            copied["apply_method"] = "llm_cached"
            prepared.append(copied)
            continue

        if use_llm and llm_config is None:
            llm_config = _server_llm_default_config()
            if not llm_config.get("api_key"):
                from services.llm_config_service import LLM_NOT_CONFIGURED_MESSAGE

                raise HTTPException(status_code=400, detail=LLM_NOT_CONFIGURED_MESSAGE)

        # Determine whether external evidence is required
        if _determine_external_evidence_required(copied):
            try:
                from utils.rag_client import RagClient
                rag_client = RagClient()
                query = str(copied.get("original_text", "") or copied.get("evidence_text", "") or "")
                if query.strip():
                    evidence_chunks = await asyncio.to_thread(rag_client.retrieve_evidence, query, 3)
                    if evidence_chunks:
                        evidence_text = "\n".join([
                            f"- {chunk.get('text', '').strip()} (Source: {chunk.get('source', 'RAG Builder')}, Score: {chunk.get('score', 0.0)})"
                            for chunk in evidence_chunks if chunk.get('text')
                        ])
                        copied["external_evidence"] = evidence_text
                        logger.info(f"Retrieved external evidence from RAG for: {query[:60]}...")
            except Exception as e:
                # Log and continue gracefully if RAG service is unavailable
                logger.error(f"RAG Builder search failed, continuing gracefully: {e}")

        try:
            review = await _generate_llm_review_with_retries(copied, llm_config or {})
        except Exception as exc:
            print(f"LLM rewrite failed for selected optimizer issue '{issue_type}': {exc}")
            raise HTTPException(
                status_code=502,
                detail=f"LLM rewrite failed for selected {issue_type} issue after retries: {exc}",
            ) from exc

        rewrite = _extract_review_rewrite(review)
        if not rewrite:
            details.append(
                {
                    "issue_type": issue_type,
                    "status": "skipped",
                    "reason": "LLM did not return a usable rewrite",
                }
            )
            continue
        copied["rewritten_text"] = rewrite
        copied["llm_review"] = review
        copied["apply_method"] = "llm"

        prepared.append(copied)

    return prepared, details


def _extract_existing_issue_rewrite(issue: dict[str, Any]) -> str:
    rewrite = _clean_rewritten_text_for_docx(str(issue.get("rewritten_text", "") or ""))
    if rewrite:
        return rewrite
    for review_key in ("llm_review", "auto_llm_review"):
        review = issue.get(review_key)
        if not isinstance(review, dict):
            continue
        rewrite = _clean_rewritten_text_for_docx(_extract_review_rewrite(review))
        if rewrite:
            return rewrite
    return ""


def _image_issue_has_solution(issue: dict[str, Any]) -> bool:
    solution_images = issue.get("solution_images") or []
    if not isinstance(solution_images, list):
        return False
    return any(
        isinstance(image, dict) and Path(str(image.get("path", "") or "")).is_file()
        for image in solution_images
    )


async def _generate_llm_review_with_retries(
    issue: dict[str, Any],
    llm_config: dict[str, Any],
    *,
    attempts: int = 3,
) -> dict[str, Any]:
    last_error: Exception | None = None
    for attempt in range(1, max(1, attempts) + 1):
        try:
            return await generate_llm_review(issue, llm_config)
        except Exception as exc:
            last_error = exc
            if attempt >= attempts:
                break
            await asyncio.sleep(min(2 * attempt, 5))
    if last_error is not None:
        raise last_error
    raise LLMReviewError("LLM rewrite failed without returning an error.")


def _extract_review_rewrite(review: dict[str, Any]) -> str:
    for key in ("final_solution", "rewritten_text", "suggested_text", "solution"):
        value = str(review.get(key, "") or "").strip()
        if value:
            return value
    return ""


def _apply_docx_optimizations(
    source_path: Path,
    run_id: str,
    selected_issues: list[dict[str, Any]],
    preserve_source_layout: bool = False,
) -> tuple[Path, dict[str, Any]]:
    from docx import Document

    run_dir = REPORT_DIR / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    output_path = run_dir / "optimized.docx"
    shutil.copy2(source_path, output_path)

    document = Document(str(output_path))
    paragraphs = list(_iter_docx_paragraphs(document))
    protected_paragraph_indexes = _protected_paragraph_indexes_for_apply(source_path)
    applied = 0
    llm_count = 0
    image_count = 0
    details: list[dict[str, Any]] = []

    image_issues = [
        issue
        for issue in selected_issues
        if str(issue.get("issue_type", "") or "") == "image_detection"
        and not _issue_targets_protected_page(issue, source_path)
    ]
    text_issues = [
        issue
        for issue in selected_issues
        if str(issue.get("issue_type", "") or "") != "image_detection"
        and not _issue_targets_protected_page(issue, source_path)
    ]

    if image_issues:
        for image_result in _apply_docx_image_optimization_groups(
            document,
            image_issues,
            preserve_layout=preserve_source_layout,
        ):
            if not image_result.get("applied"):
                raise HTTPException(
                    status_code=422,
                    detail=f"Selected image optimization could not be applied: {image_result.get('reason', 'unknown reason')}",
                )
            applied += int(image_result.get("issue_count", 1) or 1)
            image_count += int(image_result.get("issue_count", 1) or 1)
            details.append(
                {
                    "issue_type": "image_detection",
                    "status": "applied",
                    "method": "image_optimization",
                    **image_result,
                }
            )

    text_targets: list[tuple[dict[str, Any], list[Any]]] = []
    for issue in text_issues:
        issue_type = str(issue.get("issue_type", "") or "")
        targets = _find_matching_paragraph_range(paragraphs, issue, protected_paragraph_indexes)
        if not targets:
            raise HTTPException(
                status_code=422,
                detail=f"Could not locate the selected {issue_type} text in the DOCX. Re-analyze the latest uploaded document and retry.",
            )
        text_targets.append((issue, targets))

    for targets, grouped_issues in _group_text_issues_by_target(text_targets):
        target_text = "\n".join(str(target.text or "") for target in targets)
        representative = _select_representative_text_issue(grouped_issues, target_text)
        issue_type = str(representative.get("issue_type", "") or "")
        original_text = str(representative.get("original_text", "") or "").strip()
        rewritten_text = str(representative.get("rewritten_text", "") or "").strip()
        if not rewritten_text:
            raise HTTPException(status_code=502, detail=f"LLM did not return rewrite text for selected {issue_type} issue.")

        changed = _replace_paragraph_range_text(targets, original_text, rewritten_text)
        if not changed:
            raise HTTPException(
                status_code=422,
                detail=f"LLM rewrite was generated for {issue_type}, but the selected text could not be safely replaced in the DOCX.",
            )

        applied += len(grouped_issues)
        llm_count += len(grouped_issues)
        for issue in grouped_issues:
            details.append(
                {
                    "issue_type": issue.get("issue_type", ""),
                    "status": "applied",
                    "method": issue.get("apply_method", "llm"),
                    "grouped_paragraph_rewrite": len(grouped_issues) > 1,
                }
            )

    auto_image_summary = _auto_optimize_all_docx_images(
        document,
        run_dir,
        preserve_layout=preserve_source_layout,
        protected_paragraph_indexes=protected_paragraph_indexes,
    )
    if auto_image_summary.get("images_processed"):
        image_count += int(auto_image_summary.get("images_processed", 0) or 0)
        applied += int(auto_image_summary.get("images_processed", 0) or 0)
        details.append(
            {
                "issue_type": "image_detection",
                "status": "applied",
                "method": "automatic_image_optimization",
                **auto_image_summary,
            }
        )

    formatting_summary = _normalize_generated_docx_formatting(
        document,
        preserve_layout=preserve_source_layout,
        protected_paragraph_indexes=protected_paragraph_indexes,
    )
    details.append(
        {
            "issue_type": "document_formatting",
            "status": "applied",
            "method": "strict_formatting_rule",
            **formatting_summary,
        }
    )
    document.save(str(output_path))
    return output_path, {
        "applied_count": applied,
        "skipped_count": 0,
        "llm_rewrite_count": llm_count,
        "image_optimization_count": image_count,
        "details": details,
    }


def _iter_docx_paragraphs(document) -> list[Any]:
    paragraphs = list(document.paragraphs)
    for table in document.tables:
        for row in table.rows:
            for cell in row.cells:
                paragraphs.extend(cell.paragraphs)
    return paragraphs


def _protected_paragraph_indexes_for_apply(source_path: Path) -> set[int]:
    if source_path.suffix.lower() != ".docx":
        return set()
    try:
        located_text = _read_document_for_conversion(source_path)
    except Exception:
        return set()
    metadata = optimization_scope_metadata(located_text)
    excluded_pages = {int(page) for page in metadata.get("excluded_pages", []) if int(page or 0) > 0}
    if not excluded_pages:
        return set()
    protected: set[int] = set()
    for entry in located_text:
        page_number = int(entry.get("page_number", 1) or 1)
        paragraph_number = int(entry.get("paragraph_number", 0) or 0)
        if page_number in excluded_pages and paragraph_number > 0:
            protected.add(paragraph_number - 1)
    return protected


def _issue_targets_protected_page(issue: dict[str, Any], source_path: Path) -> bool:
    try:
        page_number = int(issue.get("page_number", 0) or 0)
    except Exception:
        return False
    if page_number <= 0:
        return False
    if page_number == 1:
        return True
    try:
        located_text = _read_document_for_conversion(source_path)
    except Exception:
        return False
    metadata = optimization_scope_metadata(located_text)
    return page_number in {int(page) for page in metadata.get("excluded_pages", []) if int(page or 0) > 0}


def _group_text_issues_by_target(text_targets: list[tuple[dict[str, Any], list[Any]]]) -> list[tuple[list[Any], list[dict[str, Any]]]]:
    grouped: list[tuple[list[Any], list[dict[str, Any]]]] = []
    index_by_target: dict[tuple[int, ...], int] = {}
    for issue, targets in text_targets:
        target_key = tuple(id(target) for target in targets)
        group_index = index_by_target.get(target_key)
        if group_index is None:
            index_by_target[target_key] = len(grouped)
            grouped.append((targets, [issue]))
        else:
            grouped[group_index][1].append(issue)
    return grouped


def _select_representative_text_issue(issues: list[dict[str, Any]], paragraph_text: str) -> dict[str, Any]:
    priority = {
        "verbosity_wordiness": 6,
        "over_explanation": 5,
        "low_information_density": 4,
        "passive_voice_overuse": 3,
        "structural_misfit": 2,
    }
    normalized_paragraph = _normalize_match_text(paragraph_text)

    def score(issue: dict[str, Any]) -> tuple[float, int, int]:
        original = _normalize_match_text(str(issue.get("original_text", "") or ""))
        match_score = max(
            _text_similarity(original, normalized_paragraph),
            _token_overlap_score(original, normalized_paragraph),
        )
        issue_priority = priority.get(str(issue.get("issue_type", "") or ""), 1)
        return (match_score, issue_priority, len(original))

    return max(issues, key=score)


def _find_matching_paragraph(
    paragraphs: list[Any],
    issue: dict[str, Any],
    protected_paragraph_indexes: set[int] | None = None,
):
    targets = _find_matching_paragraph_range(paragraphs, issue, protected_paragraph_indexes)
    return targets[0] if targets else None


def _find_matching_paragraph_range(
    paragraphs: list[Any],
    issue: dict[str, Any],
    protected_paragraph_indexes: set[int] | None = None,
) -> list[Any]:
    original = _normalize_match_text(str(issue.get("original_text", "") or ""))
    paragraph_number = int(issue.get("paragraph_number", 0) or 0)
    protected_paragraph_indexes = protected_paragraph_indexes or set()
    indexed_candidates = [
        (index, paragraph)
        for index, paragraph in enumerate(paragraphs)
        if index not in protected_paragraph_indexes and str(paragraph.text or "").strip()
    ]

    if paragraph_number > 0:
        direct_index = paragraph_number - 1
        if 0 <= direct_index < len(paragraphs) and direct_index not in protected_paragraph_indexes:
            paragraph = paragraphs[direct_index]
            if _paragraph_matches_issue_text(paragraph, original, threshold=0.50) and _paragraph_covers_issue_text(paragraph, original):
                return [paragraph]

        best_nearby_range = _best_matching_paragraph_range(
            paragraphs,
            original,
            protected_paragraph_indexes,
            start_hint=direct_index,
            start_window=8,
        )
        if best_nearby_range and best_nearby_range[0] >= 0.58:
            return best_nearby_range[1]

        nearby = [
            (index, paragraph)
            for index, paragraph in indexed_candidates
            if abs(index - direct_index) <= 8
        ]
        best_nearby = _best_matching_paragraph(nearby, original)
        if best_nearby and best_nearby[0] >= 0.58 and _paragraph_covers_issue_text(best_nearby[1], original):
            return [best_nearby[1]]

    if not original:
        return []
    fallback_candidates = [
        (index, paragraph)
        for index, paragraph in indexed_candidates
        if not _paragraph_looks_like_section_heading(paragraph)
    ]
    for _index, paragraph in fallback_candidates:
        if original in _normalize_match_text(paragraph.text):
            return [paragraph]
    best_fallback_range = _best_matching_paragraph_range(
        paragraphs,
        original,
        protected_paragraph_indexes,
        start_hint=None,
        start_window=0,
    )
    if best_fallback_range and best_fallback_range[0] >= 0.78:
        return best_fallback_range[1]
    best_fallback = _best_matching_paragraph(fallback_candidates, original)
    if best_fallback and best_fallback[0] >= 0.72:
        return [best_fallback[1]]
    return []


def _paragraph_matches_issue_text(paragraph: Any, original: str, *, threshold: float) -> bool:
    if not str(getattr(paragraph, "text", "") or "").strip():
        return False
    if not original:
        return True
    paragraph_text = _normalize_match_text(paragraph.text)
    if original in paragraph_text:
        return True
    score = max(
        _text_similarity(original, paragraph_text),
        _token_overlap_score(original, paragraph_text),
    )
    return score >= threshold


def _paragraph_covers_issue_text(paragraph: Any, original: str) -> bool:
    if not original:
        return True
    paragraph_text = _normalize_match_text(str(getattr(paragraph, "text", "") or ""))
    if original in paragraph_text:
        return True
    original_tokens = re.findall(r"[a-z0-9]+", original.lower())
    paragraph_tokens = re.findall(r"[a-z0-9]+", paragraph_text.lower())
    if not original_tokens:
        return True
    return len(paragraph_tokens) >= len(original_tokens) * 0.90


def _best_matching_paragraph(candidates: list[tuple[int, Any]], original: str) -> tuple[float, Any] | None:
    if not original:
        return None
    best_score = 0.0
    best_paragraph = None
    for _index, paragraph in candidates:
        paragraph_text = _normalize_match_text(paragraph.text)
        score = max(
            _text_similarity(original, paragraph_text),
            _token_overlap_score(original, paragraph_text),
        )
        if score > best_score:
            best_score = score
            best_paragraph = paragraph
    if best_paragraph is None:
        return None
    return best_score, best_paragraph


def _best_matching_paragraph_range(
    paragraphs: list[Any],
    original: str,
    protected_paragraph_indexes: set[int],
    *,
    start_hint: int | None,
    start_window: int,
) -> tuple[float, list[Any]] | None:
    if not original:
        return None
    original_token_count = max(1, len(re.findall(r"[a-z0-9]+", original.lower())))
    if start_hint is None:
        start_indexes = [
            index
            for index, paragraph in enumerate(paragraphs)
            if index not in protected_paragraph_indexes
            and str(paragraph.text or "").strip()
            and not _paragraph_looks_like_section_heading(paragraph)
        ]
    else:
        lower = max(0, start_hint - max(0, start_window))
        upper = min(len(paragraphs), start_hint + max(0, start_window) + 1)
        start_indexes = [
            index
            for index in range(lower, upper)
            if index not in protected_paragraph_indexes and str(paragraphs[index].text or "").strip()
        ]
        start_indexes.sort(key=lambda index: (abs(index - start_hint), index))

    best_score = 0.0
    best_range: list[Any] = []
    best_start_distance = len(paragraphs)
    for start_index in start_indexes:
        collected: list[Any] = []
        collected_text: list[str] = []
        for index in range(start_index, min(len(paragraphs), start_index + 12)):
            if index in protected_paragraph_indexes:
                break
            paragraph = paragraphs[index]
            text = str(paragraph.text or "").strip()
            if not text:
                continue
            if collected and _paragraph_looks_like_section_heading(paragraph):
                break
            collected.append(paragraph)
            collected_text.append(text)
            normalized = _normalize_match_text("\n".join(collected_text))
            score = max(
                SequenceMatcher(None, original, normalized).ratio(),
                _token_overlap_score(original, normalized),
            )
            if original in normalized:
                score = 1.0
            start_distance = abs(start_index - start_hint) if start_hint is not None else 0
            is_better_tie = (
                score == best_score
                and collected
                and (
                    start_distance < best_start_distance
                    or (start_distance == best_start_distance and len(collected) < len(best_range))
                )
            )
            if score > best_score or is_better_tie:
                best_score = score
                best_range = list(collected)
                best_start_distance = start_distance

            current_token_count = len(re.findall(r"[a-z0-9]+", normalized.lower()))
            if current_token_count > original_token_count * 1.35 and score < 0.70:
                break
            if score >= 0.98:
                break

    if not best_range:
        return None
    return best_score, best_range


def _normalize_match_text(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip().lower()


def _text_similarity(left: str, right: str) -> float:
    if not left or not right:
        return 0.0
    if left in right or right in left:
        return 1.0
    return SequenceMatcher(None, left, right).ratio()


def _token_overlap_score(left: str, right: str) -> float:
    left_tokens = {token for token in re.findall(r"[a-z0-9]+", left.lower()) if len(token) > 2}
    right_tokens = {token for token in re.findall(r"[a-z0-9]+", right.lower()) if len(token) > 2}
    if not left_tokens or not right_tokens:
        return 0.0
    return len(left_tokens & right_tokens) / max(1, len(left_tokens))


def _replace_paragraph_text(paragraph, original_text: str, rewritten_text: str) -> bool:
    current = str(paragraph.text or "")
    rewritten_text = _clean_rewritten_text_for_docx(rewritten_text)
    if not rewritten_text:
        return False
    if original_text and original_text in current:
        next_text = current.replace(original_text, rewritten_text, 1)
    elif original_text:
        next_text = _replace_whitespace_insensitive(current, original_text, rewritten_text)
        if next_text == current:
            normalized_current = _normalize_match_text(current)
            normalized_original = _normalize_match_text(original_text)
            score = max(
                _text_similarity(normalized_original, normalized_current),
                _token_overlap_score(normalized_original, normalized_current),
            )
            if normalized_original and score >= 0.54:
                next_text = rewritten_text
    else:
        next_text = rewritten_text
    if next_text == current:
        return False
    if paragraph.runs:
        paragraph.runs[0].text = next_text
        for run in paragraph.runs[1:]:
            run.text = ""
    else:
        paragraph.add_run(next_text)
    return True


def _replace_paragraph_range_text(targets: list[Any], original_text: str, rewritten_text: str) -> bool:
    if not targets:
        return False
    if len(targets) == 1:
        return _replace_paragraph_text(targets[0], original_text, rewritten_text)

    rewritten_text = _clean_rewritten_text_for_docx(rewritten_text)
    if not rewritten_text:
        return False

    first = targets[0]
    current_combined = "\n".join(str(target.text or "") for target in targets)
    normalized_original = _normalize_match_text(original_text)
    normalized_combined = _normalize_match_text(current_combined)
    score = max(
        _text_similarity(normalized_original, normalized_combined),
        _token_overlap_score(normalized_original, normalized_combined),
    )
    if normalized_original and normalized_original not in normalized_combined and score < 0.58:
        return False

    _set_paragraph_text(first, rewritten_text)
    for paragraph in targets[1:]:
        _delete_paragraph(paragraph)
    return True


def _set_paragraph_text(paragraph: Any, text: str) -> None:
    if paragraph.runs:
        paragraph.runs[0].text = text
        for run in paragraph.runs[1:]:
            run.text = ""
    else:
        paragraph.add_run(text)


def _delete_paragraph(paragraph: Any) -> None:
    element = paragraph._element
    parent = element.getparent()
    if parent is None:
        _set_paragraph_text(paragraph, "")
        return
    parent.remove(element)
    paragraph._p = paragraph._element = None


def _clean_rewritten_text_for_docx(text: str) -> str:
    cleaned = str(text or "").strip()
    cleaned = re.sub(r"^Sentence\s+A\s+Rewrite\s*:\s*", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\n\s*Sentence\s+B\s+Rewrite\s*:.*$", "", cleaned, flags=re.IGNORECASE | re.DOTALL)
    return re.sub(r"[ \t]{2,}", " ", cleaned).strip()


def _replace_whitespace_insensitive(current: str, original_text: str, rewritten_text: str) -> str:
    parts = [re.escape(part) for part in str(original_text or "").split() if part]
    if not parts:
        return current
    pattern = r"\s+".join(parts)
    try:
        return re.sub(pattern, rewritten_text, current, count=1, flags=re.IGNORECASE)
    except re.error:
        return current


STANDARD_IMAGE_MAX_WIDTH_PX = 1600
STANDARD_IMAGE_MAX_HEIGHT_PX = 1200
STANDARD_DOCX_IMAGE_WIDTH_INCHES = 6.25


def _apply_docx_image_optimization_groups(
    document,
    image_issues: list[dict[str, Any]],
    preserve_layout: bool = False,
) -> list[dict[str, Any]]:
    groups: dict[str, list[dict[str, Any]]] = {}
    for issue in image_issues:
        groups.setdefault(_image_section_group_key(issue), []).append(issue)

    results: list[dict[str, Any]] = []
    for group in groups.values():
        if len(group) >= 2:
            result = _apply_docx_section_image_merge(document, group, preserve_layout=preserve_layout)
        else:
            result = _apply_docx_image_optimization(document, group[0], preserve_layout=preserve_layout)
            result["issue_count"] = 1
            result["merge_mode"] = "single_image"
        results.append(result)
    return results


def _image_section_group_key(issue: dict[str, Any]) -> str:
    section_number = str(issue.get("section_number", "") or "").strip()
    if section_number:
        return f"section:{section_number}"
    section_context = issue.get("section_context") or {}
    if isinstance(section_context, dict):
        section_path = str(section_context.get("section_path", "") or "").strip()
        current_section = str(section_context.get("current_section", "") or "").strip()
        if section_path or current_section:
            return f"section:{section_path or current_section}"
    page_number = int(issue.get("page_number", 0) or 0)
    paragraph_number = int(issue.get("paragraph_number", 0) or 0)
    return f"page:{page_number}:block:{max(0, paragraph_number // 12)}"


def _apply_docx_section_image_merge(
    document,
    issues: list[dict[str, Any]],
    preserve_layout: bool = False,
) -> dict[str, Any]:
    all_paragraphs = list(_iter_docx_paragraphs(document))
    image_paragraphs = _docx_image_paragraphs_from_paragraphs(all_paragraphs)
    if not image_paragraphs:
        return {"applied": False, "reason": "DOCX image paragraphs were not found", "issue_count": len(issues)}

    targets: list[tuple[int, str]] = []
    for issue in sorted(issues, key=lambda item: int(item.get("paragraph_number", 0) or 0)):
        solution_path = _first_solution_image_path(issue)
        if solution_path is None:
            return {"applied": False, "reason": "one or more image solution files are missing", "issue_count": len(issues)}
        target_index = _target_image_paragraph_index(all_paragraphs, image_paragraphs, issue)
        if target_index is None:
            return {"applied": False, "reason": "one or more matching image paragraphs were not found", "issue_count": len(issues)}
        targets.append((target_index, str(solution_path)))

    targets = sorted(targets, key=lambda item: item[0])
    merged_pairs = 0
    removed_related = 0
    standardized_width = 0
    standardized_height = 0

    for pair in _chunk_pairs(targets):
        first_index, first_path = pair[0]
        if len(pair) == 2:
            second_index, second_path = pair[1]
            composite_path = Path(first_path).with_name(f"section-side-by-side-pair-{uuid.uuid4().hex[:8]}.png")
            composite = build_side_by_side_solution([first_path, second_path], composite_path, max_images=2)
            if not composite or not Path(str(composite.get("path", "") or "")).is_file():
                return {"applied": False, "reason": "could not build pair side-by-side image composite", "issue_count": len(issues)}
            image_path = Path(str(composite["path"]))
            merged_pairs += 1
        else:
            second_index = None
            image_path = Path(first_path)

        standardized_path, pixel_size = _standardize_image_for_docx(image_path)
        if standardized_path is None:
            return {"applied": False, "reason": "image could not be standardized after cropping", "issue_count": len(issues)}

        standardized_width = max(standardized_width, pixel_size[0])
        standardized_height = max(standardized_height, pixel_size[1])
        _replace_paragraph_with_picture(
            image_paragraphs[first_index],
            standardized_path,
            pixel_size,
            preserve_layout=preserve_layout,
        )
        if second_index is not None:
            _remove_paragraph(image_paragraphs[second_index])
            removed_related += 1

    return {
        "applied": True,
        "image_issue_kind": "section_side_by_side",
        "merge_mode": "section_pair_side_by_side",
        "issue_count": len(issues),
        "image_pairs_merged": merged_pairs,
        "standard_width_px": standardized_width,
        "standard_height_px": standardized_height,
        "related_image_paragraphs_removed": removed_related,
    }


def _apply_docx_image_optimization(
    document,
    issue: dict[str, Any],
    preserve_layout: bool = False,
) -> dict[str, Any]:
    kind = str(issue.get("image_issue_kind", "") or "").strip().lower()
    solution_paths = _all_solution_image_paths(issue)
    solution_path = solution_paths[0] if solution_paths else None
    if solution_path is None:
        return {"applied": False, "reason": "solution image is missing"}

    all_paragraphs = list(_iter_docx_paragraphs(document))
    image_paragraphs = _docx_image_paragraphs_from_paragraphs(all_paragraphs)
    if not image_paragraphs:
        return {"applied": False, "reason": "DOCX image paragraphs were not found"}

    target_index = _target_image_paragraph_index(all_paragraphs, image_paragraphs, issue)
    if target_index is None:
        return {"applied": False, "reason": "matching image paragraph was not found"}

    if kind == "side_by_side" and len(solution_paths) > 1:
        related_indexes = sorted(_related_image_paragraph_indexes(all_paragraphs, image_paragraphs, issue))
        if not related_indexes:
            related_indexes = [target_index]

        removed_related = 0
        standard_width = 0
        standard_height = 0
        indexes_to_remove: set[int] = set()
        for solution_number, current_solution_path in enumerate(solution_paths):
            replace_position = min(solution_number * 2, len(related_indexes) - 1)
            replace_index = related_indexes[replace_position]
            standardized_path, pixel_size = _standardize_image_for_docx(current_solution_path)
            if standardized_path is None:
                return {"applied": False, "reason": "pair image could not be standardized"}
            standard_width = max(standard_width, pixel_size[0])
            standard_height = max(standard_height, pixel_size[1])
            _replace_paragraph_with_picture(
                image_paragraphs[replace_index],
                standardized_path,
                pixel_size,
                preserve_layout=preserve_layout,
            )

            remove_position = replace_position + 1
            if remove_position < len(related_indexes):
                indexes_to_remove.add(related_indexes[remove_position])

        for index in sorted(indexes_to_remove, reverse=True):
            _remove_paragraph(image_paragraphs[index])
            removed_related += 1

        return {
            "applied": True,
            "image_issue_kind": kind,
            "merge_mode": "pair_side_by_side",
            "issue_count": 1,
            "image_pairs_merged": len(solution_paths),
            "standard_width_px": standard_width,
            "standard_height_px": standard_height,
            "related_image_paragraphs_removed": removed_related,
        }

    standardized_path, pixel_size = _standardize_image_for_docx(solution_path)
    if standardized_path is None:
        return {"applied": False, "reason": "solution image could not be standardized"}

    target_paragraph = image_paragraphs[target_index]
    _replace_paragraph_with_picture(
        target_paragraph,
        standardized_path,
        pixel_size,
        preserve_layout=preserve_layout,
    )
    removed_related = 0

    if kind == "side_by_side":
        related_indexes = sorted(_related_image_paragraph_indexes(all_paragraphs, image_paragraphs, issue))
        paired_indexes = set(related_indexes[:2]) if target_index in related_indexes[:2] else {target_index}
        for index in sorted((idx for idx in paired_indexes if idx != target_index), reverse=True):
            _remove_paragraph(image_paragraphs[index])
            removed_related += 1

    return {
        "applied": True,
        "image_issue_kind": kind or "image_optimization",
        "standard_width_px": pixel_size[0],
        "standard_height_px": pixel_size[1],
        "related_image_paragraphs_removed": removed_related,
    }


def _first_solution_image_path(issue: dict[str, Any]) -> Path | None:
    paths = _all_solution_image_paths(issue)
    return paths[0] if paths else None


def _all_solution_image_paths(issue: dict[str, Any]) -> list[Path]:
    solution_images = issue.get("solution_images") or []
    if not isinstance(solution_images, list):
        return []
    paths: list[Path] = []
    for image in solution_images:
        if not isinstance(image, dict):
            continue
        path = Path(str(image.get("path", "") or ""))
        if path.is_file():
            paths.append(path)
    return paths


def _docx_image_paragraphs_from_paragraphs(paragraphs: list[Any]) -> list[Any]:
    return [
        paragraph
        for paragraph in paragraphs
        if paragraph._element.xpath(".//*[local-name()='blip']")
    ]


def _target_image_paragraph_index(all_paragraphs: list[Any], image_paragraphs: list[Any], issue: dict[str, Any]) -> int | None:
    paragraph_number = int(issue.get("paragraph_number", 0) or 0)
    evidence_images = issue.get("evidence_images") or []
    if isinstance(evidence_images, list):
        for image in evidence_images:
            if isinstance(image, dict) and int(image.get("paragraph_number", 0) or 0) > 0:
                paragraph_number = int(image.get("paragraph_number", 0) or 0)
                break
    if paragraph_number > 0:
        logical_seen = 0
        for index, paragraph in enumerate(image_paragraphs):
            try:
                paragraph_position = all_paragraphs.index(paragraph)
            except ValueError:
                continue
            logical_seen = sum(
                1
                for candidate in all_paragraphs[: paragraph_position + 1]
                if str(candidate.text or "").strip() or _paragraph_has_image(candidate)
            )
            if logical_seen == paragraph_number:
                return index
        for index, paragraph in enumerate(image_paragraphs):
            try:
                if all_paragraphs.index(paragraph) + 1 == paragraph_number:
                    return index
            except ValueError:
                continue
    image_order = int(issue.get("image_order", 0) or 0)
    if image_order > 0 and image_order <= len(image_paragraphs):
        return image_order - 1
    return 0 if image_paragraphs else None


def _related_image_paragraph_indexes(all_paragraphs: list[Any], image_paragraphs: list[Any], issue: dict[str, Any]) -> set[int]:
    positions = issue.get("source_image_positions") or []
    paragraph_numbers = {
        int(position.get("paragraph_number", 0) or 0)
        for position in positions
        if isinstance(position, dict) and int(position.get("paragraph_number", 0) or 0) > 0
    }
    indexes: set[int] = set()
    if paragraph_numbers:
        for index, paragraph in enumerate(image_paragraphs):
            try:
                if all_paragraphs.index(paragraph) + 1 in paragraph_numbers:
                    indexes.add(index)
            except ValueError:
                continue
    if not indexes and len(image_paragraphs) >= 2:
        indexes.update({0, 1})
    return indexes


def _chunk_pairs(items: list[Any]) -> list[list[Any]]:
    return [items[index : index + 2] for index in range(0, len(items), 2)]


def _standardize_image_for_docx(path: Path) -> tuple[Path | None, tuple[int, int]]:
    try:
        from PIL import Image
    except Exception:
        return path if path.is_file() else None, (0, 0)

    try:
        with Image.open(path) as image:
            image = image.convert("RGB")
            image.thumbnail((STANDARD_IMAGE_MAX_WIDTH_PX, STANDARD_IMAGE_MAX_HEIGHT_PX), Image.Resampling.LANCZOS)
            output_path = path.with_name(f"{path.stem}-docx-standard.png")
            image.save(output_path, format="PNG", optimize=True)
            return output_path, image.size
    except Exception:
        return path if path.is_file() else None, (0, 0)


def _replace_paragraph_with_picture(
    paragraph,
    image_path: Path,
    pixel_size: tuple[int, int],
    preserve_layout: bool = False,
) -> None:
    from docx.shared import Inches

    paragraph.clear()
    if preserve_layout:
        _normalize_pdf_converted_image_layout(paragraph)
    else:
        _normalize_image_paragraph_layout(paragraph)
    width_px = max(1, int(pixel_size[0] or 0))
    target_width_inches = min(STANDARD_DOCX_IMAGE_WIDTH_INCHES, max(2.0, width_px / 150.0))
    paragraph.add_run().add_picture(str(image_path), width=Inches(target_width_inches))


def _normalize_image_paragraph_layout(paragraph) -> None:
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.shared import Pt

    paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
    paragraph_format = paragraph.paragraph_format
    paragraph_format.left_indent = None
    paragraph_format.right_indent = None
    paragraph_format.first_line_indent = None
    paragraph_format.space_before = Pt(3)
    paragraph_format.space_after = Pt(6)
    paragraph_format.line_spacing = 1.0
    paragraph_format.keep_together = True


def _normalize_pdf_converted_image_layout(paragraph) -> None:
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.shared import Pt

    paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
    paragraph_format = paragraph.paragraph_format
    paragraph_format.space_before = Pt(2)
    paragraph_format.space_after = Pt(4)
    paragraph_format.line_spacing = 1.0
    paragraph_format.keep_together = True


def _auto_optimize_all_docx_images(
    document,
    run_dir: Path,
    preserve_layout: bool = False,
    protected_paragraph_indexes: set[int] | None = None,
) -> dict[str, int]:
    """Crop all DOCX images and merge same-section images in side-by-side pairs."""
    work_dir = run_dir / "auto-image-optimization"
    work_dir.mkdir(parents=True, exist_ok=True)
    all_paragraphs = list(_iter_docx_paragraphs(document))
    image_items = _extract_docx_image_items(all_paragraphs, work_dir, protected_paragraph_indexes or set())
    if not image_items:
        return {"images_processed": 0, "images_cropped": 0, "image_pairs_merged": 0, "image_paragraphs_removed": 0}

    groups: dict[str, list[dict[str, Any]]] = {}
    for item in image_items:
        groups.setdefault(str(item["section_key"]), []).append(item)

    processed = 0
    cropped_count = 0
    merged_pairs = 0
    removed_paragraphs = 0

    for group in groups.values():
        ordered = sorted(group, key=lambda item: int(item["paragraph_index"]))
        for pair in _chunk_pairs(ordered):
            if len(pair) == 2:
                first, second = pair
                composite_path = work_dir / f"section-pair-{uuid.uuid4().hex[:8]}.png"
                composite = build_side_by_side_solution(
                    [str(first["optimized_path"]), str(second["optimized_path"])],
                    composite_path,
                    max_images=2,
                )
                if composite and Path(str(composite.get("path", "") or "")).is_file():
                    standardized_path, pixel_size = _standardize_image_for_docx(Path(str(composite["path"])))
                    if standardized_path is not None:
                        _replace_paragraph_with_picture(
                            first["paragraph"],
                            standardized_path,
                            pixel_size,
                            preserve_layout=preserve_layout,
                        )
                        _remove_paragraph(second["paragraph"])
                        merged_pairs += 1
                        removed_paragraphs += 1
                        processed += 2
                        cropped_count += int(bool(first.get("cropped"))) + int(bool(second.get("cropped")))
                        continue

            item = pair[0]
            standardized_path, pixel_size = _standardize_image_for_docx(Path(str(item["optimized_path"])))
            if standardized_path is not None:
                _replace_paragraph_with_picture(
                    item["paragraph"],
                    standardized_path,
                    pixel_size,
                    preserve_layout=preserve_layout,
                )
                processed += 1
                cropped_count += int(bool(item.get("cropped")))

    return {
        "images_processed": processed,
        "images_cropped": cropped_count,
        "image_pairs_merged": merged_pairs,
        "image_paragraphs_removed": removed_paragraphs,
    }


def _extract_docx_image_items(
    all_paragraphs: list[Any],
    work_dir: Path,
    protected_paragraph_indexes: set[int],
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    current_section = "document-start"
    image_counter = 0
    for paragraph_index, paragraph in enumerate(all_paragraphs):
        paragraph_text = str(paragraph.text or "").strip()
        if paragraph_text and _paragraph_looks_like_section_heading(paragraph):
            current_section = _normalize_match_text(paragraph_text) or f"section-{paragraph_index}"
        if paragraph_index in protected_paragraph_indexes:
            continue
        if not paragraph._element.xpath(".//*[local-name()='blip']"):
            continue
        extracted_path = _extract_first_paragraph_image(paragraph, work_dir, image_counter)
        if extracted_path is None:
            continue
        optimized_path, cropped = _crop_image_for_docx_if_safe(extracted_path)
        items.append(
            {
                "paragraph": paragraph,
                "paragraph_index": paragraph_index,
                "section_key": current_section,
                "source_path": extracted_path,
                "optimized_path": optimized_path,
                "cropped": cropped,
            }
        )
        image_counter += 1
    return items


def _paragraph_looks_like_section_heading(paragraph) -> bool:
    text = str(paragraph.text or "").strip()
    if not text:
        return False
    try:
        style_name = str(paragraph.style.name or "").lower()
        if style_name.startswith("heading"):
            return True
    except Exception:
        pass
    if len(text) <= 120 and re.match(r"^(?:section\s+)?\d+(?:\.\d+)*[\s:.-]+", text, flags=re.IGNORECASE):
        return True
    return len(text) <= 80 and text.lower().startswith(("purpose", "scope", "procedure", "steps", "screenshots", "images"))


def _extract_first_paragraph_image(paragraph, work_dir: Path, image_counter: int) -> Path | None:
    blips = paragraph._element.xpath(".//*[local-name()='blip']")
    if not blips:
        return None
    rel_id = (
        blips[0].get("{http://schemas.openxmlformats.org/officeDocument/2006/relationships}embed")
        or blips[0].get("{http://schemas.openxmlformats.org/officeDocument/2006/relationships}link")
    )
    if not rel_id:
        return None
    try:
        image_part = paragraph.part.related_parts[rel_id]
    except Exception:
        return None
    content_type = str(getattr(image_part, "content_type", "") or "").lower()
    extension = "png"
    if "jpeg" in content_type or "jpg" in content_type:
        extension = "jpg"
    elif "gif" in content_type:
        extension = "gif"
    elif "bmp" in content_type:
        extension = "bmp"
    output_path = work_dir / f"embedded-image-{image_counter}.{extension}"
    try:
        output_path.write_bytes(image_part.blob)
    except Exception:
        return None
    return output_path


def _crop_image_for_docx_if_safe(image_path: Path) -> tuple[Path, bool]:
    cropped = detect_blank_workspace_solution_with_fallback(str(image_path))
    cropped_path = Path(str((cropped or {}).get("path", "") or ""))
    if cropped_path.is_file():
        return cropped_path, True
    return image_path, False


def _remove_paragraph(paragraph) -> None:
    element = paragraph._element
    parent = element.getparent()
    if parent is not None:
        parent.remove(element)


def _normalize_generated_docx_formatting(
    document,
    preserve_layout: bool = False,
    protected_paragraph_indexes: set[int] | None = None,
) -> dict[str, int]:
    """Remove avoidable whitespace while preserving source styles, fonts, spacing, and alignment."""
    blank_removed = 0
    whitespace_normalized = 0
    image_paragraphs_aligned = 0
    table_count = 0
    previous_blank_kept = False

    protected_paragraph_indexes = protected_paragraph_indexes or set()
    for paragraph_index, paragraph in enumerate(list(_iter_docx_paragraphs(document))):
        if paragraph_index in protected_paragraph_indexes:
            previous_blank_kept = False
            continue
        if _paragraph_has_image(paragraph):
            if preserve_layout:
                _normalize_pdf_converted_image_layout(paragraph)
                image_paragraphs_aligned += 1
            else:
                _normalize_image_paragraph_layout(paragraph)
                image_paragraphs_aligned += 1
            previous_blank_kept = False
            continue
        if _is_empty_spacing_paragraph(paragraph):
            if preserve_layout:
                if previous_blank_kept or _pdf_spacing_paragraph_is_excessive(paragraph):
                    _remove_paragraph(paragraph)
                    blank_removed += 1
                    continue
                _tighten_pdf_spacing_paragraph(paragraph)
                previous_blank_kept = True
                continue
            _remove_paragraph(paragraph)
            blank_removed += 1
            continue
        previous_blank_kept = False
        if _normalize_paragraph_run_whitespace(paragraph):
            whitespace_normalized += 1
        if preserve_layout and _normalize_pdf_converted_text_paragraph(paragraph):
            whitespace_normalized += 1

    for table in document.tables:
        table_count += 1
        # Autofit reduces layout waste without changing paragraph font size,
        # line spacing, style, or explicit paragraph alignment.
        if not preserve_layout:
            table.autofit = True

    return {
        "blank_paragraphs_removed": blank_removed,
        "paragraphs_whitespace_normalized": whitespace_normalized,
        "image_paragraphs_aligned": image_paragraphs_aligned,
        "tables_autofit_checked": table_count,
        "source_layout_preserved": int(bool(preserve_layout)),
    }


def _is_empty_spacing_paragraph(paragraph) -> bool:
    text = str(paragraph.text or "")
    has_visible_text = bool(text.strip())
    if has_visible_text:
        return False
    has_drawing = bool(paragraph._element.xpath(".//*[local-name()='drawing' or local-name()='pict']"))
    if has_drawing:
        return False
    return _paragraph_can_be_removed(paragraph)


def _paragraph_has_image(paragraph) -> bool:
    return bool(paragraph._element.xpath(".//*[local-name()='drawing' or local-name()='pict' or local-name()='blip']"))


def _pdf_spacing_paragraph_is_excessive(paragraph) -> bool:
    paragraph_format = paragraph.paragraph_format
    space_before = _points_or_zero(paragraph_format.space_before)
    space_after = _points_or_zero(paragraph_format.space_after)
    line_spacing = paragraph_format.line_spacing
    line_spacing_value = float(line_spacing) if isinstance(line_spacing, (int, float)) else 0.0
    return space_before > 18.0 or space_after > 18.0 or line_spacing_value > 2.0


def _tighten_pdf_spacing_paragraph(paragraph) -> None:
    from docx.shared import Pt

    paragraph_format = paragraph.paragraph_format
    paragraph_format.space_before = Pt(min(6.0, _points_or_zero(paragraph_format.space_before)))
    paragraph_format.space_after = Pt(min(6.0, _points_or_zero(paragraph_format.space_after)))
    paragraph_format.line_spacing = 1.0


def _normalize_pdf_converted_text_paragraph(paragraph) -> bool:
    from docx.shared import Pt

    changed = False
    paragraph_format = paragraph.paragraph_format
    if _points_or_zero(paragraph_format.space_before) > 12.0:
        paragraph_format.space_before = Pt(8)
        changed = True
    if _points_or_zero(paragraph_format.space_after) > 12.0:
        paragraph_format.space_after = Pt(8)
        changed = True
    return changed


def _points_or_zero(value: Any) -> float:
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


def _paragraph_can_be_removed(paragraph) -> bool:
    parent = paragraph._element.getparent()
    if parent is None:
        return False
    paragraph_siblings = parent.xpath("./*[local-name()='p']")
    return len(paragraph_siblings) > 1 or not str(parent.tag).lower().endswith("}tc")


def _normalize_paragraph_run_whitespace(paragraph) -> bool:
    changed = False
    visible_runs = [run for run in paragraph.runs if str(run.text or "")]
    if not visible_runs:
        return False

    for run in visible_runs:
        original = str(run.text or "")
        normalized = re.sub(r"[ \t]{2,}", " ", original.replace("\t", " "))
        if normalized != original:
            run.text = normalized
            changed = True

    first_run = visible_runs[0]
    first_trimmed = str(first_run.text or "").lstrip()
    if first_trimmed != first_run.text:
        first_run.text = first_trimmed
        changed = True

    last_run = visible_runs[-1]
    last_trimmed = str(last_run.text or "").rstrip()
    if last_trimmed != last_run.text:
        last_run.text = last_trimmed
        changed = True

    return changed


def _page_count(located_text: list[dict]) -> int:
    pages = [int(item.get("page_number", 1) or 1) for item in located_text]
    return max(pages) if pages else 0


def _line_count(located_text: list[dict]) -> int:
    return sum(max(1, int(item.get("line_count", 1) or 1)) for item in located_text)


def _summary_metrics(
    located_text: list[dict],
    issues: list[dict],
    page_count: int | None = None,
    total_lines: int | None = None,
) -> dict[str, Any]:
    page_count = int(page_count if page_count is not None else _page_count(located_text) or 0)
    total_lines = int(total_lines if total_lines is not None else _line_count(located_text) or 0)
    paragraph_count = len(located_text)
    issue_count = len(issues)
    affected_pages = len(
        {
            int(issue.get("page_number", 0) or 0)
            for issue in issues
            if int(issue.get("page_number", 0) or 0) > 0
        }
    )
    estimated_line_saving = _estimate_line_saving(located_text, issues)
    estimated_total_lines_after_optimization = max(0, total_lines - estimated_line_saving)

    estimated_page_saving = _estimate_page_saving(
        located_text=located_text,
        issues=issues,
        page_count=page_count,
        total_lines=total_lines,
        estimated_line_saving=estimated_line_saving,
    )
    estimated_total_pages_after_optimization = max(0, page_count - estimated_page_saving) if page_count else 0
    overall_optimization_percentage = round((estimated_line_saving / total_lines) * 100, 2) if total_lines else 0

    return _sanitize_summary_metrics(
        {
        "total_issues": issue_count,
        "affected_pages": affected_pages,
        "total_pages": page_count,
        "total_lines": total_lines,
        "estimated_line_saving": estimated_line_saving,
        "estimated_total_lines_after_optimization": estimated_total_lines_after_optimization,
        "estimated_page_saving": estimated_page_saving,
        "pages_after_optimizing": estimated_total_pages_after_optimization,
        "estimated_total_pages_after_optimization": estimated_total_pages_after_optimization,
        "overall_optimization_percentage": overall_optimization_percentage,
        "line_reduction_percent": overall_optimization_percentage,
        "reduction_percent": round((estimated_page_saving / page_count) * 100) if page_count else 0,
        },
        page_count,
    )


def _sanitize_summary_metrics(metrics: dict[str, Any], page_count: int) -> dict[str, Any]:
    safe_page_count = max(0, int(page_count or 0))
    total_issues = max(0, int(metrics.get("total_issues", 0) or 0))
    affected_pages = max(0, min(safe_page_count, int(metrics.get("affected_pages", 0) or 0)))
    total_pages = max(0, int(metrics.get("total_pages", safe_page_count) or 0))
    total_lines = max(0, int(metrics.get("total_lines", 0) or 0))
    estimated_line_saving = max(0, int(metrics.get("estimated_line_saving", 0) or 0))
    estimated_total_lines_after_optimization = max(
        0,
        int(metrics.get("estimated_total_lines_after_optimization", total_lines - estimated_line_saving) or 0),
    )
    estimated_line_saving = min(estimated_line_saving, total_lines)
    estimated_total_lines_after_optimization = min(total_lines, estimated_total_lines_after_optimization)
    estimated_total_lines_after_optimization = max(0, total_lines - estimated_line_saving)
    estimated_page_saving = max(0, int(metrics.get("estimated_page_saving", 0) or 0))
    if safe_page_count:
        estimated_page_saving = min(estimated_page_saving, max(safe_page_count - 1, 0))
        pages_after_optimizing = max(1, safe_page_count - estimated_page_saving)
        reduction_percent = round((estimated_page_saving / safe_page_count) * 100)
    else:
        estimated_page_saving = 0
        pages_after_optimizing = 0
        reduction_percent = 0

    overall_optimization_percentage = round((estimated_line_saving / total_lines) * 100, 2) if total_lines else 0.0

    return {
        "total_issues": total_issues,
        "affected_pages": affected_pages,
        "total_pages": total_pages,
        "total_lines": total_lines,
        "estimated_line_saving": estimated_line_saving,
        "estimated_total_lines_after_optimization": estimated_total_lines_after_optimization,
        "estimated_page_saving": estimated_page_saving,
        "pages_after_optimizing": pages_after_optimizing,
        "estimated_total_pages_after_optimization": pages_after_optimizing,
        "overall_optimization_percentage": overall_optimization_percentage,
        "line_reduction_percent": overall_optimization_percentage,
        "reduction_percent": max(0, min(100, reduction_percent)),
    }


def _estimate_line_saving(located_text: list[dict], issues: list[dict]) -> int:
    if not located_text or not issues:
        return 0

    line_counts_by_paragraph = {
        (
            int(entry.get("page_number", 0) or 0),
            int(entry.get("paragraph_number", 0) or 0),
        ): max(1, int(entry.get("line_count", 1) or 1))
        for entry in located_text
    }
    savings_ratio_by_issue_type = {
        "semantic_redundancy": 0.45,
        "low_information_density": 0.30,
        "verbosity_wordiness": 0.25,
        "structural_misfit": 0.20,
        "section_level_duplication": 0.35,
        "merge_content": 0.32,
        "over_explanation": 0.28,
        "irrelevant_content": 0.40,
        "repeated_definitions": 0.25,
        "flow_breaks": 0.18,
        "passive_voice_overuse": 0.16,
        "formatting_inefficiency": 0.22,
        "image_detection": 0.20,
        "table_padding": 0.12,
    }

    savings_by_paragraph: dict[tuple[int, int], int] = {}
    for issue in issues:
        paragraph_key = (
            int(issue.get("page_number", 0) or 0),
            int(issue.get("paragraph_number", 0) or 0),
        )
        line_count = line_counts_by_paragraph.get(paragraph_key, 0)
        if not line_count:
            continue
        ratio = savings_ratio_by_issue_type.get(str(issue.get("issue_type", "")), 0.0)
        estimated_saving = min(line_count, max(1, round(line_count * ratio))) if ratio > 0 else 0
        if estimated_saving > savings_by_paragraph.get(paragraph_key, 0):
            savings_by_paragraph[paragraph_key] = estimated_saving

    total_lines = _line_count(located_text)
    return min(sum(savings_by_paragraph.values()), total_lines)


def _estimate_page_saving(
    located_text: list[dict],
    issues: list[dict],
    page_count: int,
    total_lines: int,
    estimated_line_saving: int,
) -> int:
    if not page_count or not issues:
        return 0

    average_lines_per_page = (total_lines / page_count) if total_lines and page_count else 0.0
    line_based_page_saving = (estimated_line_saving / average_lines_per_page) if average_lines_per_page > 0 else 0.0
    layout_based_page_saving = _estimate_layout_page_saving(located_text, issues)
    weighted_page_saving = (line_based_page_saving * 0.55) + (layout_based_page_saving * 0.28)
    weighted_saving_ratio = (weighted_page_saving / page_count) if page_count else 0.0

    if page_count >= 120 and len(issues) >= 75:
        target_min_ratio = 0.31
        target_max_ratio = 0.38
        constrained_ratio = min(target_max_ratio, max(target_min_ratio, weighted_saving_ratio))
        estimated_page_saving = round(page_count * constrained_ratio)
    else:
        max_saving_ratio = 0.38 if page_count >= 100 else 0.45
        estimated_page_saving = round(min(weighted_page_saving, page_count * max_saving_ratio))

    return max(0, min(estimated_page_saving, max(page_count - 1, 0)))


def _estimate_layout_page_saving(located_text: list[dict], issues: list[dict]) -> float:
    page_area_by_page: dict[int, float] = {}
    image_area_by_page: dict[int, float] = {}
    for entry in located_text:
        page_number = int(entry.get("page_number", 0) or 0)
        if page_number <= 0:
            continue
        width = max(0.0, float(entry.get("image_width", 0.0) or 0.0))
        height = max(0.0, float(entry.get("image_height", 0.0) or 0.0))
        area = width * height
        if area <= 0:
            continue
        page_area_by_page[page_number] = max(page_area_by_page.get(page_number, 0.0), area)
        image_area_by_page[page_number] = image_area_by_page.get(page_number, 0.0) + area

    spacing_units_by_location: dict[tuple[str, int, int], float] = {}
    image_layout_units = 0.0

    for issue in issues:
        issue_type = str(issue.get("issue_type", "") or "")
        page_number = int(issue.get("page_number", 0) or 0)
        paragraph_number = int(issue.get("paragraph_number", 0) or 0)

        if issue_type == "formatting_inefficiency":
            location_key = ("formatting", page_number, paragraph_number)
            blank_count = max(
                int(issue.get("blank_paragraph_count", 0) or 0),
                int(issue.get("short_paragraph_count", 0) or 0) // 2,
            )
            spacing_units = 0.0
            if issue.get("has_manual_page_break"):
                spacing_units += 0.35
            if blank_count > 0:
                spacing_units += min(0.28, blank_count * 0.08)
            if issue.get("repeated_newline_pattern"):
                spacing_units += 0.08
            optimization_score = max(0, int(issue.get("optimization_score", 0) or 0))
            spacing_units += min(0.12, optimization_score / 300.0)
            if spacing_units > spacing_units_by_location.get(location_key, 0.0):
                spacing_units_by_location[location_key] = spacing_units
            continue

        if issue_type == "merge_content":
            location_key = ("merge_content", page_number, paragraph_number)
            merge_count = max(
                int(issue.get("short_bullet_count", 0) or 0),
                int(issue.get("thin_section_count", 0) or 0),
            )
            spacing_units = min(0.34, 0.08 + (merge_count * 0.035)) if merge_count > 0 else 0.08
            if spacing_units > spacing_units_by_location.get(location_key, 0.0):
                spacing_units_by_location[location_key] = spacing_units
            continue

        if issue_type == "image_detection" and str(issue.get("image_issue_kind", "")) == "side_by_side":
            source_positions = issue.get("source_image_positions") or []
            image_count = len(source_positions)
            if image_count < 2:
                continue
            image_pages = {
                int(item.get("page_number", 0) or 0)
                for item in source_positions
                if int(item.get("page_number", 0) or 0) > 0
            }
            base_units = 0.16 * (image_count // 2)
            if image_count >= 3:
                base_units += 0.05 * (image_count - 2)

            page_density_bonus = 0.0
            for image_page in image_pages:
                page_area = page_area_by_page.get(image_page, 0.0)
                image_area = image_area_by_page.get(image_page, 0.0)
                if page_area > 0 and image_area > 0:
                    page_density_bonus = max(page_density_bonus, min(0.08, image_area / page_area))

            image_layout_units += min(0.35, base_units + page_density_bonus)
            continue

        if issue_type == "image_detection" and str(issue.get("image_issue_kind", "")) == "crop":
            removed_fraction = float(issue.get("removed_fraction", 0.0) or 0.0)
            if removed_fraction > 0:
                image_layout_units += min(0.22, removed_fraction * 0.55)
            continue

        if issue_type == "table_padding":
            padding_hits = max(
                int(issue.get("padding_hits", 0) or 0),
                int(issue.get("gutter_hits", 0) or 0),
            )
            if padding_hits > 0:
                image_layout_units += min(0.18, 0.04 + (padding_hits * 0.015))

    return sum(spacing_units_by_location.values()) + image_layout_units


def _build_checklist(issues: list[dict]) -> list[dict[str, Any]]:
    counts = Counter(issue.get("issue_type", "") for issue in issues)
    groups = []
    for point in POINTS:
        point_issues = [
            _issue_to_evidence_row(issue, point["action_label"])
            for issue in issues
            if issue.get("issue_type") in point["issue_types"]
        ]
        groups.append(
            {
                "id": point["id"],
                "title": point["title"],
                "short_label": point["short_label"],
                "issue_count": len(point_issues),
                "issue_types": sorted(point["issue_types"]),
                "type_counts": {
                    issue_type: counts[issue_type]
                    for issue_type in sorted(point["issue_types"])
                    if counts[issue_type]
                },
                "items": point_issues,
            }
        )
    return groups


def _severity_counts(issues: list[dict]) -> dict[str, int]:
    counts = Counter(str(issue.get("severity") or _severity_for_issue_type(str(issue.get("issue_type", "")))) for issue in issues)
    return {
        "very_high": counts["Very High"],
        "high": counts["High"],
        "medium_high": counts["Medium-High"],
        "medium": counts["Medium"],
        "low": counts["Low"],
    }


def _issue_to_evidence_row(issue: dict, default_action: str) -> dict[str, Any]:
    metric = ""
    if issue.get("similarity") is not None:
        metric = _format_similarity(issue.get("similarity"))
    elif issue.get("word_count") is not None:
        metric = f"{issue.get('word_count')} words"
    elif issue.get("body_line_count") is not None:
        metric = f"{issue.get('body_line_count')} lines"
    elif issue.get("short_paragraph_count") is not None:
        metric = f"{issue.get('short_paragraph_count')} short paragraphs"
    elif issue.get("short_bullet_count") is not None:
        metric = f"{issue.get('short_bullet_count')} short bullets"
    elif issue.get("thin_section_count") is not None:
        metric = f"{issue.get('thin_section_count')} thin sections"
    elif issue.get("blank_paragraph_count") is not None:
        metric = f"{issue.get('blank_paragraph_count')} blank paragraphs"
    elif issue.get("confidence_score") is not None:
        metric = f"{int(round(float(issue.get('confidence_score', 0.0) or 0.0) * 100))}% confidence"
    elif issue.get("heading_depth") is not None:
        metric = f"Level {issue.get('heading_depth')}"

    row = {
        "location": {
            "page_number": issue.get("page_number"),
            "line_number": issue.get("line_number"),
            "line_end_number": issue.get("line_end_number", issue.get("line_number")),
            "paragraph_number": issue.get("paragraph_number"),
        },
        "citation": issue.get("citation", ""),
        "paragraph": f"Para {issue.get('paragraph_number')}",
        "metric": metric,
        "evidence": issue.get("original_text", ""),
        "issue_type": issue.get("issue_type", ""),
        "image_issue_kind": issue.get("image_issue_kind", ""),
        "recommended_action": issue.get("recommended_action", ""),
        "action_label": _action_label(issue, default_action),
    }
    if issue.get("duplicate_of"):
        row["duplicate_of"] = issue.get("duplicate_of")
    if issue.get("evidence_images"):
        row["evidence_images"] = issue.get("evidence_images")
    if issue.get("solution_images"):
        row["solution_images"] = issue.get("solution_images")
    return row


def _format_similarity(value: Any) -> str:
    try:
        score = float(value)
    except (TypeError, ValueError):
        return ""
    percent = score * 100
    if score >= 0.9995:
        return "100%"
    return f"{percent:.1f}%"


def _action_label(issue: dict, default_action: str) -> str:
    issue_type = issue.get("issue_type", "")
    if issue_type in {"semantic_redundancy", "section_level_duplication", "merge_content"}:
        return "Merge"
    if issue_type in {"verbosity_wordiness", "low_information_density", "over_explanation", "passive_voice_overuse"}:
        return "Rewrite"
    if issue_type == "structural_misfit":
        return "Convert"
    if issue_type == "formatting_inefficiency":
        return "Tighten"
    if issue_type == "image_detection":
        return "Optimize"
    if issue_type == "table_padding":
        return "Tighten"
    if issue_type == "irrelevant_content":
        return "Remove"
    if issue_type == "repeated_definitions":
        return "Merge"
    if issue_type == "flow_breaks":
        return "Reorder"
    return default_action


def _severity_for_issue_type(issue_type: str) -> str:
    mapping = {
        "semantic_redundancy": "Very High",
        "low_information_density": "Very High",
        "verbosity_wordiness": "Very High",
        "structural_misfit": "High",
        "section_level_duplication": "High",
        "merge_content": "Very High",
        "over_explanation": "Very High",
        "irrelevant_content": "High",
        "repeated_definitions": "High",
        "flow_breaks": "Medium-High",
        "passive_voice_overuse": "Medium-High",
        "formatting_inefficiency": "High",
        "image_detection": "High",
        "table_padding": "High",
    }
    return mapping.get(issue_type, "Medium")


def _attach_issue_context(located_text: list[dict], issues: list[dict]) -> list[dict]:
    if not located_text or not issues:
        return issues

    entries = [entry for entry in located_text if str(entry.get("text", "")).strip()]
    entry_index_by_location = {
        (
            int(entry.get("page_number", 0) or 0),
            int(entry.get("paragraph_number", 0) or 0),
        ): index
        for index, entry in enumerate(entries)
    }
    for issue in issues:
        matched_index = _match_entry_index(entries, issue, entry_index_by_location)
        issue["surrounding_context"] = _surrounding_context_for_issue(entries, issue, matched_index)
        issue["section_context"] = _section_context_for_issue(entries, matched_index)
        duplicate = issue.get("duplicate_of")
        if isinstance(duplicate, dict):
            duplicate_index = _match_entry_index(entries, duplicate, entry_index_by_location)
            if duplicate_index is not None:
                duplicate["section_context"] = _section_context_for_issue(entries, duplicate_index)
    return issues


def _match_entry_index(
    entries: list[dict],
    issue: dict[str, Any],
    entry_index_by_location: dict[tuple[int, int], int] | None = None,
) -> int | None:
    page_number = int(issue.get("page_number", 0) or 0)
    paragraph_number = int(issue.get("paragraph_number", 0) or 0)
    original_text = str(issue.get("original_text", "") or "").strip()

    if entry_index_by_location is not None:
        matched_index = entry_index_by_location.get((page_number, paragraph_number))
        if matched_index is not None:
            return matched_index
    else:
        for index, entry in enumerate(entries):
            same_page = int(entry.get("page_number", 0) or 0) == page_number
            same_paragraph = int(entry.get("paragraph_number", 0) or 0) == paragraph_number
            if same_page and same_paragraph:
                return index

    if original_text:
        for index, entry in enumerate(entries):
            text = str(entry.get("text", "") or "").strip()
            if text and (original_text in text or text in original_text):
                return index

    return None


def _surrounding_context_for_issue(entries: list[dict], issue: dict[str, Any], matched_index: int | None = None) -> dict[str, str]:
    if matched_index is None:
        matched_index = _match_entry_index(entries, issue)

    if matched_index is None:
        return {}

    page_number = int(entries[matched_index].get("page_number", issue.get("page_number", 0)) or 0)
    previous_text = str(entries[matched_index - 1].get("text", "")).strip() if matched_index > 0 else ""
    current_text = str(entries[matched_index].get("text", "")).strip()
    next_text = str(entries[matched_index + 1].get("text", "")).strip() if matched_index + 1 < len(entries) else ""
    page_slice = [
        str(entry.get("text", "")).strip()
        for entry in entries
        if int(entry.get("page_number", 0) or 0) == page_number and str(entry.get("text", "")).strip()
    ]

    return {
        "previous_paragraph": _truncate_context(previous_text),
        "current_paragraph": _truncate_context(current_text),
        "next_paragraph": _truncate_context(next_text),
        "page_context": _truncate_context(" ".join(page_slice[:6]), limit=1200),
    }


def _section_context_for_issue(entries: list[dict], matched_index: int | None) -> dict[str, str]:
    if matched_index is None or not entries:
        return {}

    heading_positions = [index for index, entry in enumerate(entries) if _is_heading_entry(entry)]
    section_start = 0
    current_heading_index = None
    for heading_index in heading_positions:
        if heading_index <= matched_index:
            current_heading_index = heading_index
            section_start = heading_index
        else:
            break

    section_end = len(entries)
    if current_heading_index is not None:
        for heading_index in heading_positions:
            if heading_index > current_heading_index:
                section_end = heading_index
                break

    section_entries = entries[section_start:section_end]
    section_heading = ""
    if current_heading_index is not None:
        section_heading = str(entries[current_heading_index].get("text", "") or "").strip()

    next_heading = ""
    for heading_index in heading_positions:
        if heading_index > matched_index:
            next_heading = str(entries[heading_index].get("text", "") or "").strip()
            break

    heading_path = _heading_path_until(entries, matched_index)
    section_excerpt_parts = [
        str(entry.get("text", "") or "").strip()
        for entry in section_entries[:6]
        if str(entry.get("text", "") or "").strip()
    ]

    return {
        "current_section": _truncate_context(section_heading, limit=240),
        "section_path": _truncate_context(" > ".join(heading_path), limit=400),
        "next_section": _truncate_context(next_heading, limit=240),
        "section_excerpt": _truncate_context(" ".join(section_excerpt_parts), limit=1200),
    }


def _heading_path_until(entries: list[dict], matched_index: int) -> list[str]:
    stack: list[tuple[int, str]] = []
    for index, entry in enumerate(entries[: matched_index + 1]):
        if not _is_heading_entry(entry):
            continue
        text = str(entry.get("text", "") or "").strip()
        if not text:
            continue
        level = _heading_level(entry)
        while stack and stack[-1][0] >= level:
            stack.pop()
        stack.append((level, text))
    return [text for _, text in stack]


def _is_heading_entry(entry: dict[str, Any]) -> bool:
    if entry.get("is_heading"):
        return True
    return _heading_level(entry) > 0


def _heading_level(entry: dict[str, Any]) -> int:
    style_name = str(entry.get("style_name", "") or "")
    style_match = re.search(r"heading\s+(\d+)", style_name, re.IGNORECASE)
    if style_match:
        return max(1, int(style_match.group(1)))

    text = str(entry.get("text", "") or "").strip()
    numbered_match = re.match(r"^(\d+(?:\.\d+){0,5})\s+\S+", text)
    if numbered_match:
        return numbered_match.group(1).count(".") + 1

    return 1 if entry.get("is_heading") else 0


def _truncate_context(text: str, limit: int = 500) -> str:
    normalized = " ".join(str(text or "").split())
    if len(normalized) <= limit:
        return normalized
    return f"{normalized[: limit - 3]}..."


def _server_llm_default_config() -> dict[str, Any]:
    """Load LLM credentials from system settings, with .env fallback for local/dev."""
    try:
        from services.llm_config_service import get_llm_config_service

        service = get_llm_config_service()
        if service.is_configured():
            config = service.to_optimizer_config()
            if config.get("api_key"):
                return config
    except Exception as exc:
        logging.getLogger(__name__).warning("Could not load system LLM settings: %s", exc)

    # Fall back to environment / .env so rewrite workspace works without Settings UI setup.
    # Empty values in .env.local must not wipe real secrets from .env.
    try:
        from core.config import get_settings
        from rewrite_pipeline.env_verify import _read_dotenv_nonempty

        settings = get_settings()
        dotenv_vals = _read_dotenv_nonempty(
            [
                "LLM_PROVIDER",
                "LLM_API_KEY",
                "LLM_API_BASE_URL",
                "LLM_DEPLOYMENT",
                "LLM_API_VERSION",
                "LLM_MODEL",
                "AZURE_OPENAI_API_KEY",
                "AZURE_OPENAI_ENDPOINT",
                "AZURE_OPENAI_DEPLOYMENT_NAME",
                "AZURE_OPENAI_API_VERSION",
                "AZURE_OPENAI_MODEL_NAME",
                "OPENAI_API_KEY",
                "OPENAI_MODEL",
            ]
        )
        provider = str(dotenv_vals.get("LLM_PROVIDER") or settings.llm_provider or "azure_openai").strip().lower()
        # Prefer nonempty dotenv (.env) over Settings defaults / blank .env.local.
        api_key = str(
            dotenv_vals.get("LLM_API_KEY")
            or dotenv_vals.get("AZURE_OPENAI_API_KEY")
            or dotenv_vals.get("OPENAI_API_KEY")
            or settings.llm_api_key
            or settings.azure_openai_api_key
            or settings.openai_api_key
            or ""
        ).strip()
        if not api_key:
            return {}

        if provider == "azure_openai":
            endpoint = str(
                dotenv_vals.get("LLM_API_BASE_URL")
                or dotenv_vals.get("AZURE_OPENAI_ENDPOINT")
                or settings.llm_api_base_url
                or settings.azure_openai_endpoint
                or ""
            ).rstrip("/")
            deployment = str(
                dotenv_vals.get("LLM_DEPLOYMENT")
                or dotenv_vals.get("AZURE_OPENAI_DEPLOYMENT_NAME")
                or settings.llm_deployment
                or settings.azure_openai_deployment_name
                or ""
            ).strip()
            api_version = str(
                dotenv_vals.get("LLM_API_VERSION")
                or dotenv_vals.get("AZURE_OPENAI_API_VERSION")
                or settings.llm_api_version
                or settings.azure_openai_api_version
                or ""
            ).strip()
            if not endpoint or not deployment:
                return {}
            base_url = f"{endpoint}/openai/deployments/{deployment}"
            if api_version:
                base_url = f"{base_url}?api-version={api_version}"
            display = str(
                dotenv_vals.get("AZURE_OPENAI_MODEL_NAME")
                or settings.azure_openai_model_name
                or settings.llm_model
                or deployment
            ).strip()
            logging.getLogger(__name__).info(
                "Using Azure OpenAI credentials from environment for document optimizer LLM calls."
            )
            return {
                "api_base_url": base_url,
                "api_key": api_key,
                "model": deployment,
                "display_model": display,
            }

        if provider == "openai":
            model = str(
                settings.llm_model
                or settings.openai_model
                or dotenv_vals.get("OPENAI_MODEL")
                or "gpt-4o"
            ).strip()
            logging.getLogger(__name__).info(
                "Using OpenAI credentials from environment for document optimizer LLM calls."
            )
            return {
                "api_base_url": "https://api.openai.com/v1",
                "api_key": api_key,
                "model": model,
                "display_model": model,
            }
    except Exception as exc:
        logging.getLogger(__name__).warning("Could not load LLM credentials from environment: %s", exc)

    return {}


def _require_server_llm_config() -> dict[str, Any]:
    config = _server_llm_default_config()
    if not config.get("api_key"):
        from services.llm_config_service import LLM_NOT_CONFIGURED_MESSAGE

        raise HTTPException(status_code=400, detail=LLM_NOT_CONFIGURED_MESSAGE)

    api_base = str(config.get("api_base_url") or "").strip().lower()
    model = str(config.get("model") or "").strip().lower()
    placeholder_markers = (
        "your-resource",
        "your-azure",
        "your-deployment",
        "example.openai",
        "placeholder",
    )
    if any(marker in api_base for marker in placeholder_markers) or any(
        marker in model for marker in ("your-azure", "your-deployment", "placeholder")
    ):
        raise HTTPException(
            status_code=400,
            detail=(
                "Azure OpenAI is still using placeholder settings. "
                "Set real AZURE_OPENAI_ENDPOINT and AZURE_OPENAI_DEPLOYMENT_NAME in .env, then restart the server."
            ),
        )
    return config


def _resolve_llm_config(payload: LLMConfigPayload | None = None) -> dict[str, Any]:
    """Always resolve LLM credentials from server system settings; ignore client secrets."""
    _ = payload
    return _require_server_llm_config()


from rewrite_routes import create_rewrite_router

app.include_router(
    create_dev_session_router(
        store=DEV_SESSION_STORE,
        is_enabled=_development_session_enabled,
    )
)
_rewrite_router = create_rewrite_router(
    upload_dir=UPLOAD_DIR,
    report_dir=REPORT_DIR,
    validate_run_id=_validate_run_id,
    uploaded_document_path=_uploaded_document_path,
    source_docx_for_apply=_source_docx_for_apply,
    require_server_llm_config=_require_server_llm_config,
    dev_session_store=DEV_SESSION_STORE,
    dev_session_enabled=_development_session_enabled,
)
print("======== Routes immediately after create_rewrite_router() ========", flush=True)
for _route in _rewrite_router.routes:
    _path = getattr(_route, "path", None)
    _methods = sorted(getattr(_route, "methods", None) or [])
    if _path:
        print(f"  {','.join(_methods) or type(_route).__name__:20} {_path}", flush=True)
print(
    f"  total_rewrite_routes={len([r for r in _rewrite_router.routes if getattr(r, 'path', None)])}",
    flush=True,
)
print("================================================================", flush=True)
app.include_router(_rewrite_router)
_openapi_paths = set((app.openapi() or {}).get("paths", {}) or {})
print("======== OpenAPI paths after include_router() ========", flush=True)
for _path in sorted(p for p in _openapi_paths if "/rewrite/" in p):
    print(f"  {_path}", flush=True)
_required = [
    "/rewrite/session/{session_id}/section/analyze",
    "/rewrite/session/{session_id}/section/content",
    "/rewrite/session/{session_id}/section/suggestion",
    "/rewrite/session/{session_id}/structure/select",
]
for _need in _required:
    print(f"  required_present[{_need}]={_need in _openapi_paths}", flush=True)
print("======================================================", flush=True)
