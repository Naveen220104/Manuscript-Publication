"""Image optimization for the interactive rewrite workspace (crop + side-by-side)."""
from __future__ import annotations

import logging
import shutil
import uuid
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


def _path_from_image_ref(image: dict[str, Any] | None) -> str:
    if not isinstance(image, dict):
        return ""
    return str(image.get("path") or "").strip()


def _copy_into_session_assets(source: str | Path, evidence_dir: Path | None, label: str) -> str:
    """Copy an image into the rewrite session assets directory so preview can serve it."""
    source_path = Path(str(source or "")).resolve()
    if not source_path.is_file():
        return ""
    if evidence_dir is None:
        return str(source_path)
    evidence_dir.mkdir(parents=True, exist_ok=True)
    target = evidence_dir / f"{label}-{source_path.name}"
    if target.resolve() != source_path:
        shutil.copy2(source_path, target)
    return str(target.resolve())


def _ensure_solution_images(issue: dict[str, Any], evidence_dir: Path | None) -> list[dict[str, Any]]:
    """Ensure crop/side-by-side solution images exist and are staged for preview."""
    kind = str(issue.get("image_issue_kind") or "").strip().lower()
    solution_images = list(issue.get("solution_images") or [])
    evidence_images = list(issue.get("evidence_images") or [])

    if kind == "crop":
        existing = next((img for img in solution_images if _path_from_image_ref(img) and Path(_path_from_image_ref(img)).is_file()), None)
        if existing is None:
            try:
                from image_detection import detect_blank_workspace_solution_with_fallback
            except Exception as exc:
                logger.warning("Image crop helper unavailable: %s", exc)
                return []
            first = next((img for img in evidence_images if _path_from_image_ref(img)), None)
            if first is None:
                return []
            cropped = detect_blank_workspace_solution_with_fallback(
                _path_from_image_ref(first),
                allow_diagram=True,
            )
            if not cropped:
                return []
            solution_images = [cropped]
            issue["solution_images"] = solution_images
            issue["removed_fraction"] = float(cropped.get("removed_fraction", 0.0) or 0.0)

        staged: list[dict[str, Any]] = []
        for index, image in enumerate(solution_images, start=1):
            path = _path_from_image_ref(image)
            staged_path = _copy_into_session_assets(path, evidence_dir, f"crop-solution-{index}")
            if not staged_path:
                continue
            staged.append({**image, "path": staged_path, "filename": Path(staged_path).name})
        return staged

    if kind == "side_by_side":
        existing = next((img for img in solution_images if _path_from_image_ref(img) and Path(_path_from_image_ref(img)).is_file()), None)
        if existing is None:
            try:
                from image_detection import build_side_by_side_solution
            except Exception as exc:
                logger.warning("Side-by-side helper unavailable: %s", exc)
                return []
            paths = [_path_from_image_ref(img) for img in evidence_images if _path_from_image_ref(img)]
            if len(paths) < 2:
                return []
            merge_paths = paths[:3]
            first_parent = Path(merge_paths[0]).resolve().parent
            solution_path = first_parent / (
                f"side-by-side-p{int(issue.get('page_number', 0) or 0)}"
                f"-para{int(issue.get('paragraph_number', 0) or 0)}.png"
            )
            built = build_side_by_side_solution(
                merge_paths,
                solution_path,
                max_images=len(merge_paths),
                crop_inputs=True,
            )
            if not built:
                return []
            built["caption"] = "Cropped side-by-side solution"
            built["image_count"] = len(merge_paths)
            built["source_inputs_cropped"] = True
            solution_images = [built]
            issue["solution_images"] = solution_images

        staged = []
        for index, image in enumerate(solution_images, start=1):
            path = _path_from_image_ref(image)
            staged_path = _copy_into_session_assets(path, evidence_dir, f"side-by-side-solution-{index}")
            if not staged_path:
                continue
            staged.append({**image, "path": staged_path, "filename": Path(staged_path).name})
        return staged

    return []


def _image_paragraphs_for_issue(section: dict[str, Any], issue: dict[str, Any]) -> list[dict[str, Any]]:
    paragraphs = [
        paragraph
        for paragraph in (section.get("paragraphs") or [])
        if str(paragraph.get("block_type") or "") == "image"
    ]
    if not paragraphs:
        return []

    kind = str(issue.get("image_issue_kind") or "").strip().lower()
    if kind == "side_by_side":
        positions = issue.get("source_image_positions") or []
        position_paragraph_numbers = {
            int(item.get("paragraph_number", 0) or 0)
            for item in positions
            if int(item.get("paragraph_number", 0) or 0) > 0
        }
        if position_paragraph_numbers:
            matched = [
                paragraph
                for paragraph in paragraphs
                if int(paragraph.get("paragraph_number", 0) or 0) in position_paragraph_numbers
            ]
            if len(matched) >= 2:
                return matched
        # Fall back to consecutive image paragraphs around the issue paragraph.
        target_number = int(issue.get("paragraph_number", 0) or 0)
        if target_number:
            nearby = [
                paragraph
                for paragraph in paragraphs
                if abs(int(paragraph.get("paragraph_number", 0) or 0) - target_number) <= 4
            ]
            if len(nearby) >= 2:
                return nearby[:3]
        return paragraphs[:3]

    target_number = int(issue.get("paragraph_number", 0) or 0)
    if target_number:
        exact = [
            paragraph
            for paragraph in paragraphs
            if int(paragraph.get("paragraph_number", 0) or 0) == target_number
        ]
        if exact:
            return exact
    evidence_images = issue.get("evidence_images") or []
    evidence_paths = {_path_from_image_ref(image) for image in evidence_images if _path_from_image_ref(image)}
    if evidence_paths:
        matched = [
            paragraph
            for paragraph in paragraphs
            if str(paragraph.get("image_path") or "").strip() in evidence_paths
        ]
        if matched:
            return matched
    return paragraphs[:1]


def build_image_optimization_suggestion(
    *,
    section: dict[str, Any],
    issue: dict[str, Any],
    evidence_dir: Path | None = None,
) -> dict[str, Any] | None:
    """Build a category=image suggestion for crop or side-by-side layout."""
    if str(issue.get("issue_type") or "") != "image_detection":
        return None

    kind = str(issue.get("image_issue_kind") or "").strip().lower()
    if kind not in {"crop", "side_by_side"}:
        return None

    image_paragraphs = _image_paragraphs_for_issue(section, issue)
    if not image_paragraphs:
        logger.warning("Image optimization: no image paragraph found for issue %s", issue.get("id") or issue.get("issue_id"))
        return None

    # Checklist payloads sometimes only carry URLs; fall back to preview image paths.
    if not any(_path_from_image_ref(image) for image in (issue.get("evidence_images") or [])):
        issue = {
            **issue,
            "evidence_images": [
                {
                    "path": str(paragraph.get("image_path") or "").strip(),
                    "caption": str(paragraph.get("image_caption") or "Original image"),
                    "paragraph_number": int(paragraph.get("paragraph_number", 0) or 0),
                }
                for paragraph in image_paragraphs
                if str(paragraph.get("image_path") or "").strip()
            ],
        }

    solution_images = _ensure_solution_images(issue, evidence_dir)
    if not solution_images:
        logger.warning("Image optimization: no solution image for issue %s kind=%s", issue.get("id"), kind)
        return None

    evidence_images = []
    for image in (issue.get("evidence_images") or []):
        path = _path_from_image_ref(image)
        staged = _copy_into_session_assets(path, evidence_dir, "original") if path else ""
        if staged:
            evidence_images.append({**image, "path": staged, "filename": Path(staged).name})

    # If checklist didn't carry evidence images, use the mapped preview image paragraphs.
    if not evidence_images:
        for paragraph in image_paragraphs:
            path = str(paragraph.get("image_path") or "").strip()
            if not path:
                continue
            staged = _copy_into_session_assets(path, evidence_dir, "original")
            if staged:
                evidence_images.append(
                    {
                        "path": staged,
                        "filename": Path(staged).name,
                        "caption": str(paragraph.get("image_caption") or "Original image"),
                    }
                )

    action = "merge_images_side_by_side" if kind == "side_by_side" else "crop_image"
    suggestion_id = f"sug-img-{section.get('section_id')}-{issue.get('id') or issue.get('issue_id')}-{uuid.uuid4().hex[:6]}"
    target_ids = [str(paragraph.get("paragraph_id") or "") for paragraph in image_paragraphs if paragraph.get("paragraph_id")]
    optimized_path = _path_from_image_ref(solution_images[0])
    original_path = _path_from_image_ref(evidence_images[0]) if evidence_images else str(image_paragraphs[0].get("image_path") or "")

    summary = str(issue.get("recommended_action") or issue.get("reason") or "")
    if kind == "crop":
        removed = float(issue.get("removed_fraction", 0.0) or 0.0)
        if removed > 0:
            summary = f"Crop blank workspace (~{int(round(removed * 100))}%). {summary}".strip()
        else:
            summary = f"Crop blank workspace from the screenshot. {summary}".strip()
    else:
        summary = f"Place related images side by side. {summary}".strip()

    return {
        "suggestion_id": suggestion_id,
        "category": "image",
        "type": "image_optimization",
        "action": action,
        "apply_mode": "replace_image",
        "image_issue_kind": kind,
        "section_id": str(section.get("section_id") or ""),
        "section_title": str(section.get("heading") or ""),
        "issue_id": str(issue.get("id") or issue.get("issue_id") or ""),
        "issue_type": "image_detection",
        "target_paragraph_id": target_ids[0] if target_ids else "",
        "merge_paragraph_ids": target_ids if kind == "side_by_side" else [],
        "reason": summary,
        "confidence": float(issue.get("confidence_score", 0.85) or 0.85),
        "confidence_score": float(issue.get("confidence_score", 0.85) or 0.85),
        "status": "pending",
        "original_text": "[Image]",
        "optimized_text": "[Image]",
        "before_text": "[Image]",
        "after_text": "[Image]",
        "old_text": "[Image]",
        "new_text": "[Image]",
        "image_id": target_ids[0] if target_ids else "",
        "original_image": original_path,
        "optimized_image": optimized_path,
        "original_image_filename": Path(original_path).name if original_path else "",
        "optimized_image_filename": Path(optimized_path).name if optimized_path else "",
        "optimization_summary": summary,
        "evidence_images": evidence_images,
        "solution_images": solution_images,
        "optimization_result": {
            "category": "image",
            "action": action,
            "apply_mode": "replace_image",
            "image_issue_kind": kind,
            "original_image": original_path,
            "optimized_image": optimized_path,
            "optimization_summary": summary,
            "target_paragraph_id": target_ids[0] if target_ids else "",
            "merge_paragraph_ids": target_ids if kind == "side_by_side" else [],
        },
    }


def apply_image_suggestion(preview_document: dict[str, Any], suggestion: dict[str, Any]) -> dict[str, Any]:
    """Apply crop or side-by-side image optimization to the preview document only."""
    import copy

    updated = copy.deepcopy(preview_document)
    paragraphs: list[dict[str, Any]] = list(updated.get("paragraphs") or [])
    kind = str(suggestion.get("image_issue_kind") or (suggestion.get("optimization_result") or {}).get("image_issue_kind") or "").strip().lower()
    optimized_path = str(
        suggestion.get("optimized_image")
        or (suggestion.get("optimization_result") or {}).get("optimized_image")
        or _path_from_image_ref((suggestion.get("solution_images") or [{}])[0])
        or ""
    ).strip()
    if not optimized_path or not Path(optimized_path).is_file():
        raise ValueError("Image suggestion is missing a valid optimized image path.")

    target_paragraph_id = str(suggestion.get("target_paragraph_id") or "").strip()
    merge_ids = [str(item) for item in (suggestion.get("merge_paragraph_ids") or []) if str(item).strip()]
    if target_paragraph_id and target_paragraph_id not in merge_ids:
        merge_ids = [target_paragraph_id] + merge_ids

    def _index(paragraph_id: str) -> int | None:
        for index, paragraph in enumerate(paragraphs):
            if str(paragraph.get("paragraph_id")) == paragraph_id:
                return index
        return None

    keep_id = merge_ids[0] if merge_ids else target_paragraph_id
    keep_index = _index(keep_id)
    if keep_index is None:
        raise ValueError("Image suggestion target paragraph was not found in preview.")

    keep = paragraphs[keep_index]
    keep["block_type"] = "image"
    keep["image_path"] = optimized_path
    keep["image_caption"] = (
        "Cropped image"
        if kind == "crop"
        else str((suggestion.get("solution_images") or [{}])[0].get("caption") or "Side-by-side image")
    )
    keep["text"] = "[Image]"

    if kind == "side_by_side":
        remove_ids = [paragraph_id for paragraph_id in merge_ids[1:] if paragraph_id]
        for paragraph_id in remove_ids:
            index = _index(paragraph_id)
            if index is None:
                continue
            paragraphs.pop(index)
            # Re-resolve keep_index after removals.
            keep_index = _index(keep_id) or 0

    for index, paragraph in enumerate(paragraphs, start=1):
        paragraph["paragraph_number"] = index
    updated["paragraphs"] = paragraphs
    logger.info(
        "Applied image suggestion %s kind=%s keep=%s removed=%s",
        suggestion.get("suggestion_id"),
        kind,
        keep_id,
        len(merge_ids) - 1 if kind == "side_by_side" else 0,
    )
    return updated
