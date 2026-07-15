from __future__ import annotations

from pathlib import Path
from typing import Any, Sequence

_MAX_ANALYSIS_EDGE = 900
_BG_TOLERANCE = 42


def _pil_background_color(analysis: Any) -> tuple[int, int, int] | None:
    try:
        from PIL import ImageStat
    except Exception:
        return None

    aw, ah = analysis.size
    sample_w = max(2, aw // 10)
    sample_h = max(2, ah // 10)
    corners = [
        analysis.crop((0, 0, sample_w, sample_h)),
        analysis.crop((aw - sample_w, 0, aw, sample_h)),
        analysis.crop((0, ah - sample_h, sample_w, ah)),
        analysis.crop((aw - sample_w, ah - sample_h, aw, ah)),
    ]
    means = [ImageStat.Stat(corner).mean for corner in corners if corner.size[0] > 0 and corner.size[1] > 0]
    if not means:
        return None
    return tuple(int(round(sum(channel[i] for channel in means) / len(means))) for i in range(3))


def _pil_content_bounds(
    analysis: Any,
    *,
    tolerance: int = _BG_TOLERANCE,
    ignore_bottom_fraction: float = 0.0,
) -> tuple[int, int, int, int] | None:
    background = _pil_background_color(analysis)
    if background is None:
        return None

    aw, ah = analysis.size
    scan_height = max(1, int(round(ah * (1.0 - max(0.0, min(0.4, ignore_bottom_fraction))))))
    px = analysis.load()
    if px is None:
        return None

    min_x, min_y = aw, ah
    max_x, max_y = -1, -1
    ink = 0
    for yy in range(scan_height):
        for xx in range(aw):
            r, g, b = px[xx, yy]
            if abs(r - background[0]) + abs(g - background[1]) + abs(b - background[2]) <= tolerance:
                continue
            ink += 1
            if xx < min_x:
                min_x = xx
            if yy < min_y:
                min_y = yy
            if xx > max_x:
                max_x = xx
            if yy > max_y:
                max_y = yy

    if ink == 0 or max_x < min_x or max_y < min_y:
        return None
    return min_x, min_y, max_x, max_y


def _pil_right_bottom_crop_solution(
    image_path: str | Path,
    *,
    min_removed_fraction: float = 0.015,
) -> dict[str, Any] | None:
    try:
        from PIL import Image
    except Exception:
        return None

    path = Path(image_path)
    if not path.is_file():
        return None

    try:
        image = Image.open(path).convert("RGB")
    except Exception:
        return None

    width, height = image.size
    if width < 16 or height < 16:
        return None

    scale = min(1.0, float(_MAX_ANALYSIS_EDGE) / float(max(width, height)))
    analysis = image
    if scale < 1.0:
        analysis = image.resize(
            (max(1, int(round(width * scale))), max(1, int(round(height * scale)))),
            Image.Resampling.LANCZOS,
        )

    bounds = _pil_content_bounds(analysis, tolerance=30, ignore_bottom_fraction=0.08)
    if bounds is None:
        return None

    _min_x, _min_y, max_x, max_y = bounds
    padding = 14
    right = min(width, int(round((max_x + 1) / max(scale, 1e-6))) + padding)
    bottom = min(height, int(round((max_y + 1) / max(scale, 1e-6))) + padding)

    # This technique is only for removable right-side or bottom-side workspace.
    left = 0
    top = 0
    crop_w = max(1, right - left)
    crop_h = max(1, bottom - top)
    removed_area = (width * height) - (crop_w * crop_h)
    removed_fraction = float(removed_area) / float(width * height)
    if removed_fraction < min_removed_fraction:
        return None
    if crop_w / float(width) < 0.28 or crop_h / float(height) < 0.28:
        return None

    output_path = path.with_name(f"{path.stem}-cropped-solution.png")
    try:
        image.crop((left, top, right, bottom)).save(output_path)
    except Exception:
        return None

    return {
        "path": str(output_path.resolve()),
        "caption": "Cropped solution",
        "solution_kind": "crop",
        "removed_fraction": removed_fraction,
        "crop_right": int(right),
        "crop_bottom": int(bottom),
        "crop_left": left,
        "crop_top": top,
        "original_width": width,
        "original_height": height,
    }


def _pil_generic_crop_solution(
    image_path: str | Path,
    *,
    min_removed_fraction: float = 0.015,
) -> dict[str, Any] | None:
    try:
        from PIL import Image
    except Exception:
        return None

    path = Path(image_path)
    if not path.is_file():
        return None

    try:
        image = Image.open(path).convert("RGB")
    except Exception:
        return None

    width, height = image.size
    if width < 16 or height < 16:
        return None

    scale = min(1.0, float(_MAX_ANALYSIS_EDGE) / float(max(width, height)))
    analysis = image
    if scale < 1.0:
        analysis = image.resize(
            (max(1, int(round(width * scale))), max(1, int(round(height * scale)))),
            Image.Resampling.LANCZOS,
        )

    aw, ah = analysis.size
    bounds = _pil_content_bounds(analysis)
    if bounds is None:
        return None
    min_x, min_y, max_x, max_y = bounds

    padding = 10
    left = max(0, int(round(min_x / max(scale, 1e-6))) - padding)
    top = max(0, int(round(min_y / max(scale, 1e-6))) - padding)
    right = min(width, int(round((max_x + 1) / max(scale, 1e-6))) + padding)
    bottom = min(height, int(round((max_y + 1) / max(scale, 1e-6))) + padding)
    if right <= left or bottom <= top:
        return None

    removed_area = (width * height) - ((right - left) * (bottom - top))
    removed_fraction = float(removed_area) / float(width * height)
    if removed_fraction < min_removed_fraction:
        return None

    cropped = image.crop((left, top, right, bottom))
    output_path = path.with_name(f"{path.stem}-cropped-solution.png")
    try:
        cropped.save(output_path)
    except Exception:
        return None

    return {
        "path": str(output_path.resolve()),
        "caption": "Cropped solution",
        "solution_kind": "crop",
        "removed_fraction": removed_fraction,
        "crop_right": int(right),
        "crop_bottom": int(bottom),
        "crop_left": int(left),
        "crop_top": int(top),
        "original_width": width,
        "original_height": height,
    }


def _crop_is_plausible(crop: dict[str, Any] | None) -> bool:
    if not crop:
        return False
    width = max(1, int(crop.get("original_width", 0) or 0))
    height = max(1, int(crop.get("original_height", 0) or 0))
    left = int(crop.get("crop_left", 0) or 0)
    top = int(crop.get("crop_top", 0) or 0)
    right = int(crop.get("crop_right", width) or width)
    bottom = int(crop.get("crop_bottom", height) or height)
    crop_w = max(1, right - left)
    crop_h = max(1, bottom - top)
    width_frac = crop_w / float(width)
    height_frac = crop_h / float(height)
    removed_fraction = float(crop.get("removed_fraction", 0.0) or 0.0)
    removed_width_frac = max(0, width - right) / float(width)
    removed_height_frac = max(0, height - bottom) / float(height)

    # Reject unrealistically thin strips or nearly unchanged crops. SAP-style screenshots
    # can legitimately crop to a narrow left-side form while removing a large blank workspace.
    if removed_fraction < 0.015:
        return False
    if removed_width_frac == 0 and 0 < removed_height_frac < 0.12:
        return False
    if removed_height_frac == 0 and 0 < removed_width_frac < 0.12:
        return False
    is_origin_crop = left == 0 and top == 0
    if not is_origin_crop and removed_fraction < 0.20:
        return False
    min_width_frac = 0.18 if is_origin_crop and removed_fraction >= 0.30 else 0.28
    min_height_frac = 0.18 if is_origin_crop and removed_fraction >= 0.30 else 0.28
    if width_frac < min_width_frac or height_frac < min_height_frac:
        return False
    if width_frac > 0.98 and height_frac > 0.98:
        return False
    return True


def _better_crop(first: dict[str, Any] | None, second: dict[str, Any] | None) -> dict[str, Any] | None:
    valid_first = _crop_is_plausible(first)
    valid_second = _crop_is_plausible(second)
    if valid_first and not valid_second:
        return first
    if valid_second and not valid_first:
        return second
    if not valid_first and not valid_second:
        return None
    if float((second or {}).get("removed_fraction", 0.0) or 0.0) > float((first or {}).get("removed_fraction", 0.0) or 0.0):
        return second
    return first


def _build_side_by_side_solution_pil(
    image_paths: Sequence[str | Path],
    output_path: str | Path,
    *,
    max_images: int = 3,
    cell_max_width: int = 420,
    gap: int = 18,
    target_canvas_size: tuple[int, int] | None = None,
) -> dict[str, Any] | None:
    try:
        from PIL import Image, ImageOps
    except Exception:
        return None

    decoded: list[Any] = []
    for raw_path in image_paths[:max_images]:
        path = Path(raw_path)
        if not path.is_file():
            continue
        try:
            image = Image.open(path).convert("RGB")
        except Exception:
            continue
        w, h = image.size
        if w <= 0 or h <= 0:
            continue
        scale = min(1.0, float(cell_max_width) / float(max(w, 1)))
        resized = image.resize(
            (max(1, int(round(w * scale))), max(1, int(round(h * scale)))),
            Image.Resampling.LANCZOS,
        )
        framed = ImageOps.expand(resized, border=2, fill=(224, 228, 233))
        decoded.append(framed)
    if len(decoded) < 2:
        return None

    # Normalize heights (downscale only) so merged screenshots align.
    common_h = min(img.height for img in decoded)
    normalized: list[Any] = []
    for img in decoded:
        if img.height == common_h:
            normalized.append(img)
            continue
        scale = float(common_h) / float(max(1, img.height))
        normalized.append(
            img.resize(
                (max(1, int(round(img.width * scale))), common_h),
                Image.Resampling.LANCZOS,
            )
        )
    decoded = normalized

    if len(decoded) == 3:
        rows = [decoded]
    else:
        rows = [decoded[i : i + 2] for i in range(0, len(decoded), 2)]
    row_heights = [max(img.height for img in row) for row in rows]
    row_widths = [sum(img.width for img in row) + gap * (len(row) - 1) for row in rows]
    natural_canvas_w = max(row_widths)
    natural_canvas_h = sum(row_heights) + gap * (len(rows) - 1)
    if target_canvas_size is not None:
        canvas_w = max(natural_canvas_w, int(target_canvas_size[0] or 0))
        canvas_h = max(natural_canvas_h, int(target_canvas_size[1] or 0))
    else:
        canvas_w = natural_canvas_w
        canvas_h = natural_canvas_h
    canvas = Image.new("RGB", (canvas_w, canvas_h), (248, 248, 248))

    y = max(0, (canvas_h - natural_canvas_h) // 2)
    for row, row_h in zip(rows, row_heights):
        row_w = sum(img.width for img in row) + gap * (len(row) - 1)
        x = max(0, (canvas_w - row_w) // 2)
        for img in row:
            top = y + max(0, (row_h - img.height) // 2)
            canvas.paste(img, (x, top))
            x += img.width + gap
        y += row_h + gap

    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    try:
        canvas.save(out)
    except Exception:
        return None
    return {
        "path": str(out.resolve()),
        "caption": "Side-by-side solution",
        "solution_kind": "side_by_side",
        "image_count": len(decoded),
        "width": canvas_w,
        "height": canvas_h,
    }


def cropped_image_path_for_merge(image_path: str | Path) -> str:
    """Return a cropped image path when blank workspace is detected, otherwise the original path."""
    if not str(image_path or "").strip():
        return ""
    cropped = detect_blank_workspace_solution_with_fallback(image_path, min_removed_fraction=0.01, allow_diagram=True)
    cropped_path = str((cropped or {}).get("path", "") or "").strip()
    if cropped_path and Path(cropped_path).is_file():
        return cropped_path
    # Merge-specific fallback: aggressively trim uniform right/bottom padding so
    # side-by-side composites don't waste page width on blank workspace.
    edge = _pil_edge_blank_crop_solution(image_path, min_removed_fraction=0.005)
    edge_path = str((edge or {}).get("path", "") or "").strip()
    if edge_path and Path(edge_path).is_file():
        return edge_path
    return str(Path(image_path))


def _pil_edge_blank_crop_solution(
    image_path: str | Path,
    *,
    min_removed_fraction: float = 0.005,
    bg_tolerance: int = 18,
    empty_bg_fraction: float = 0.992,
    min_empty_run_cols: int = 24,
    min_empty_run_rows: int = 18,
    padding: int = 12,
) -> dict[str, Any] | None:
    """PIL-only crop that trims uniform blank right/bottom edges.

    This is intentionally conservative vs generic bbox crops: it only trims from
    the right and bottom, which is safe for most SOP screenshots.
    """
    try:
        from PIL import Image
    except Exception:
        return None

    path = Path(image_path)
    if not path.is_file():
        return None
    try:
        im = Image.open(path).convert("RGB")
    except Exception:
        return None

    width, height = im.size
    if width < 32 or height < 32:
        return None

    # Estimate background from a top-right sample (typical blank workspace region).
    sample_w = max(8, int(width * 0.08))
    sample_h = max(8, int(height * 0.08))
    sample = im.crop((max(0, width - sample_w), 0, width, sample_h))
    pixels = list(sample.getdata())
    if not pixels:
        return None
    # Median-ish background estimate using channel medians.
    rs = sorted(p[0] for p in pixels)
    gs = sorted(p[1] for p in pixels)
    bs = sorted(p[2] for p in pixels)
    mid = len(pixels) // 2
    bg = (rs[mid], gs[mid], bs[mid])

    def is_bg(px: tuple[int, int, int]) -> bool:
        return (
            abs(int(px[0]) - int(bg[0])) <= bg_tolerance
            and abs(int(px[1]) - int(bg[1])) <= bg_tolerance
            and abs(int(px[2]) - int(bg[2])) <= bg_tolerance
        )

    # Scan columns from right edge inward.
    pix = im.load()
    empty_run = 0
    crop_right = width
    for x in range(width - 1, -1, -1):
        bg_count = 0
        step = max(1, height // 240)
        for y in range(0, height, step):
            if is_bg(pix[x, y]):
                bg_count += 1
        total = max(1, (height + step - 1) // step)
        frac = float(bg_count) / float(total)
        if frac >= empty_bg_fraction:
            empty_run += 1
            if empty_run >= min_empty_run_cols:
                crop_right = x
        else:
            if empty_run >= min_empty_run_cols:
                break
            empty_run = 0

    empty_run = 0
    crop_bottom = height
    for y in range(height - 1, -1, -1):
        bg_count = 0
        step = max(1, width // 240)
        for x in range(0, max(1, crop_right), step):
            if is_bg(pix[x, y]):
                bg_count += 1
        total = max(1, (max(1, crop_right) + step - 1) // step)
        frac = float(bg_count) / float(total)
        if frac >= empty_bg_fraction:
            empty_run += 1
            if empty_run >= min_empty_run_rows:
                crop_bottom = y
        else:
            if empty_run >= min_empty_run_rows:
                break
            empty_run = 0

    crop_right = max(1, min(width, crop_right + padding))
    crop_bottom = max(1, min(height, crop_bottom + padding))

    removed_width = max(0, width - crop_right)
    removed_height = max(0, height - crop_bottom)
    if removed_width == 0 and removed_height == 0:
        return None
    removed_area = (removed_width * height) + (crop_right * removed_height)
    removed_fraction = float(removed_area) / float(max(1, width * height))
    if removed_fraction < min_removed_fraction:
        return None

    try:
        cropped = im.crop((0, 0, crop_right, crop_bottom))
        output_path = path.with_name(f"{path.stem}-edge-cropped-solution.png")
        cropped.save(output_path)
    except Exception:
        return None

    return {
        "path": str(output_path.resolve()),
        "caption": "Edge-cropped solution",
        "solution_kind": "crop",
        "removed_fraction": removed_fraction,
        "crop_right": int(crop_right),
        "crop_bottom": int(crop_bottom),
        "crop_left": 0,
        "crop_top": 0,
        "original_width": int(width),
        "original_height": int(height),
    }


def is_likely_flowchart_or_diagram(image_path: str | Path) -> bool:
    """Detect line-art flowcharts/diagrams where cropping may remove process steps."""
    try:
        import cv2
        import numpy as np
    except Exception:
        return _pil_likely_flowchart_or_diagram(image_path)

    path = Path(image_path)
    if not path.is_file():
        return False

    image = cv2.imread(str(path))
    if image is None:
        return False
    height, width = image.shape[:2]
    if width < 120 or height < 120:
        return False

    scale = min(1.0, float(_MAX_ANALYSIS_EDGE) / float(max(width, height)))
    if scale < 1.0:
        image = cv2.resize(
            image,
            (max(1, int(round(width * scale))), max(1, int(round(height * scale)))),
            interpolation=cv2.INTER_AREA,
        )

    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    hsv = cv2.cvtColor(image, cv2.COLOR_BGR2HSV)
    low_saturation_fraction = float(np.mean(hsv[:, :, 1] < 45))
    dark_mask = gray < 185
    dark_fraction = float(np.mean(dark_mask))
    if low_saturation_fraction < 0.78 or dark_fraction < 0.004 or dark_fraction > 0.22:
        return False

    edges = cv2.Canny(gray, 70, 170)
    edge_fraction = float(np.mean(edges > 0))
    if edge_fraction < 0.006:
        return False

    contours, _hierarchy = cv2.findContours(edges, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    box_like_count = 0
    connector_like_count = 0
    analysis_area = float(max(1, image.shape[0] * image.shape[1]))
    for contour in contours:
        x, y, w, h = cv2.boundingRect(contour)
        area = float(w * h)
        if area < analysis_area * 0.0004:
            continue
        aspect = w / float(max(1, h))
        if 0.25 <= aspect <= 5.0 and area >= analysis_area * 0.001:
            box_like_count += 1
        elif w >= image.shape[1] * 0.08 or h >= image.shape[0] * 0.08:
            connector_like_count += 1

    horizontal_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (24, 1))
    vertical_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (1, 24))
    horizontal_lines = cv2.morphologyEx(edges, cv2.MORPH_OPEN, horizontal_kernel)
    vertical_lines = cv2.morphologyEx(edges, cv2.MORPH_OPEN, vertical_kernel)
    line_fraction = float(np.mean((horizontal_lines > 0) | (vertical_lines > 0)))

    if box_like_count >= 4 and (connector_like_count >= 2 or line_fraction >= 0.0015):
        return True
    return low_saturation_fraction >= 0.95 and 0.01 <= dark_fraction <= 0.12 and edge_fraction >= 0.012 and line_fraction >= 0.006


def _pil_likely_flowchart_or_diagram(image_path: str | Path) -> bool:
    try:
        from PIL import Image, ImageFilter
    except Exception:
        return False

    path = Path(image_path)
    if not path.is_file():
        return False
    try:
        image = Image.open(path).convert("L")
    except Exception:
        return False

    width, height = image.size
    if width < 120 or height < 120:
        return False
    scale = min(1.0, float(_MAX_ANALYSIS_EDGE) / float(max(width, height)))
    if scale < 1.0:
        image = image.resize(
            (max(1, int(round(width * scale))), max(1, int(round(height * scale)))),
            Image.Resampling.LANCZOS,
        )
    pixels = list(image.getdata())
    dark_fraction = sum(1 for value in pixels if value < 185) / float(max(1, len(pixels)))
    if dark_fraction < 0.004 or dark_fraction > 0.22:
        return False
    edge = image.filter(ImageFilter.FIND_EDGES)
    edge_pixels = list(edge.getdata())
    edge_fraction = sum(1 for value in edge_pixels if value > 40) / float(max(1, len(edge_pixels)))
    return edge_fraction >= 0.006


def detect_blank_workspace_solution(
    image_path: str | Path,
    *,
    min_removed_fraction: float = 0.015,
) -> dict[str, Any] | None:
    """
    Detect blank right/bottom workspace in a screenshot and save a cropped solution image.

    Returns metadata with the output path when the crop is meaningful, otherwise None.
    """
    try:
        import cv2
        import numpy as np
    except Exception:
        return None

    path = Path(image_path)
    if not path.is_file():
        return None

    image = cv2.imread(str(path))
    if image is None:
        return None
    height, width = image.shape[:2]
    if height < 16 or width < 16:
        return None

    bg_tolerance = 18
    smooth_kernel = 21
    empty_bg_fraction = 0.97
    min_empty_run_cols = 60
    min_empty_run_rows = 35
    row_foreground_threshold = 0.06
    row_foreground_gap = 30
    padding = 20

    def estimate_background(top: int, bottom: int) -> Any:
        margin_left = int(width * 0.82)
        sample = image[top:bottom, margin_left:]
        if sample.size == 0:
            sample = image[top:bottom, int(width * 0.5) :]
        return np.median(sample.reshape(-1, 3), axis=0)

    def background_mask(background: Any) -> Any:
        diff = np.linalg.norm(image.astype(np.float32) - background, axis=2)
        return diff <= bg_tolerance

    def smooth_signal(signal: Any, kernel_size: int) -> Any:
        if kernel_size <= 1:
            return signal
        kernel = np.ones(kernel_size, dtype=np.float64) / kernel_size
        return np.convolve(signal, kernel, mode="same")

    def first_sustained_run_start(signal: Any, threshold: float, min_length: int) -> int | None:
        run = 0
        for index, value in enumerate(signal):
            if float(value) >= threshold:
                run += 1
                if run >= min_length:
                    return int(index - min_length + 1)
            else:
                run = 0
        return None

    def last_content_row_before_gap(signal: Any, threshold: float, min_gap: int) -> int:
        gap = 0
        last_content = 0
        for index, value in enumerate(signal):
            if float(value) >= threshold:
                last_content = index
                gap = 0
            else:
                gap += 1
                if gap >= min_gap:
                    return int(last_content)
        return int(last_content)

    def detect_status_top(gray: Any) -> int:
        row_variance = np.var(gray, axis=1)
        search_from = int(height * 0.82)
        threshold = max(80.0, float(np.percentile(row_variance[search_from:], 70)))
        for row in range(height - 1, search_from, -1):
            if float(row_variance[row]) > threshold:
                top = row
                while top > search_from and float(row_variance[top - 1]) > threshold * 0.25:
                    top -= 1
                return int(top)
        return int(height - 25)

    def detect_workspace_top() -> int:
        hsv = cv2.cvtColor(image, cv2.COLOR_BGR2HSV)
        saturation = hsv[: int(height * 0.25), :, 1].mean(axis=1)
        high_saturation_rows = np.where(saturation > 22)[0]
        if len(high_saturation_rows) == 0:
            return int(height * 0.12)
        return int(high_saturation_rows[-1] + 8)

    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    workspace_top = max(0, min(height - 1, detect_workspace_top()))
    status_top = max(workspace_top + 1, min(height, detect_status_top(gray)))
    if status_top <= workspace_top:
        return None

    background = estimate_background(workspace_top, status_top)
    is_background = background_mask(background)
    workspace = is_background[workspace_top:status_top, :]
    if workspace.size == 0:
        return None

    column_bg_fraction = workspace.mean(axis=0)
    smooth_columns = smooth_signal(column_bg_fraction, smooth_kernel)
    empty_start_col = first_sustained_run_start(
        smooth_columns,
        empty_bg_fraction,
        max(min_empty_run_cols, int(width * 0.08)),
    )
    crop_right = width if empty_start_col is None else max(1, int(empty_start_col))

    foreground = (~workspace[:, :crop_right]).astype(np.uint8)
    foreground_cols = np.where(foreground.any(axis=0))[0]
    if len(foreground_cols) > 0:
        crop_right = max(crop_right, int(foreground_cols[-1]) + 1)
    crop_right = min(width, crop_right + padding)

    row_bg_fraction = workspace[:, :crop_right].mean(axis=1)
    row_fg_fraction = 1.0 - row_bg_fraction
    smooth_bg_rows = smooth_signal(row_bg_fraction, 15)
    smooth_fg_rows = smooth_signal(row_fg_fraction, 7)
    empty_start_row = first_sustained_run_start(
        smooth_bg_rows,
        empty_bg_fraction,
        max(min_empty_run_rows, int((status_top - workspace_top) * 0.12)),
    )
    last_content_row = last_content_row_before_gap(
        smooth_fg_rows,
        row_foreground_threshold,
        row_foreground_gap,
    )

    if empty_start_row is not None and last_content_row > 0:
        content_end_row = min(int(empty_start_row) - 1, int(last_content_row))
    elif empty_start_row is not None:
        content_end_row = int(empty_start_row) - 1
    else:
        content_end_row = int(last_content_row)
    crop_bottom = min(height, workspace_top + content_end_row + 1 + padding)
    retained_foreground_rows = np.where((~is_background[:, :crop_right]).any(axis=1))[0]
    if len(retained_foreground_rows) > 0:
        crop_bottom = max(crop_bottom, min(height, int(retained_foreground_rows[-1]) + 1 + padding))

    gap_before_status = status_top - crop_bottom
    if 0 < gap_before_status <= 25:
        crop_bottom = height

    crop_right = max(1, min(crop_right, width))
    crop_bottom = max(1, min(crop_bottom, height))
    removed_width = max(0, width - crop_right)
    removed_height = max(0, height - crop_bottom)
    if removed_width == 0 and removed_height / float(height) < 0.12:
        return None
    removed_area = (removed_width * height) + (crop_right * removed_height)
    removed_fraction = float(removed_area) / float(width * height)
    if removed_fraction < min_removed_fraction:
        return None

    cropped = image[:crop_bottom, :crop_right]
    output_path = path.with_name(f"{path.stem}-cropped-solution.png")
    ok = cv2.imwrite(str(output_path), cropped)
    if not ok:
        return None

    return {
        "path": str(output_path.resolve()),
        "caption": "Cropped solution",
        "solution_kind": "crop",
        "removed_fraction": removed_fraction,
        "crop_right": crop_right,
        "crop_bottom": crop_bottom,
        "crop_left": 0,
        "crop_top": 0,
        "original_width": width,
        "original_height": height,
    }


def detect_blank_workspace_solution_with_fallback(
    image_path: str | Path,
    *,
    min_removed_fraction: float = 0.015,
    allow_diagram: bool = False,
) -> dict[str, Any] | None:
    """
    Try the SAP/workspace-specific crop first, then fall back to a generic background-bbox crop.
    """
    is_diagram = is_likely_flowchart_or_diagram(image_path)
    if is_diagram and not allow_diagram:
        return None
    if is_diagram:
        # For diagrams, only remove blank right/bottom workspace from the origin.
        # Avoid generic bounding-box crops because they may cut surrounding arrows or labels.
        primary = detect_blank_workspace_solution(image_path, min_removed_fraction=min_removed_fraction)
        if _crop_is_plausible(primary):
            return primary
        right_bottom = _pil_right_bottom_crop_solution(image_path, min_removed_fraction=min_removed_fraction)
        return right_bottom if _crop_is_plausible(right_bottom) else None

    primary = detect_blank_workspace_solution(image_path, min_removed_fraction=min_removed_fraction)
    if _crop_is_plausible(primary):
        return primary

    try:
        import cv2
        import numpy as np
    except Exception:
        right_bottom = _pil_right_bottom_crop_solution(image_path, min_removed_fraction=min_removed_fraction)
        return _better_crop(right_bottom, _pil_generic_crop_solution(image_path, min_removed_fraction=min_removed_fraction))

    path = Path(image_path)
    if not path.is_file():
        return primary if _crop_is_plausible(primary) else None
    image = cv2.imread(str(path))
    if image is None:
        return primary if _crop_is_plausible(primary) else None

    height, width = image.shape[:2]
    if height < 16 or width < 16:
        return primary if _crop_is_plausible(primary) else None

    corners = [
        image[: max(2, height // 10), : max(2, width // 10)],
        image[: max(2, height // 10), width - max(2, width // 10) :],
        image[height - max(2, height // 10) :, : max(2, width // 10)],
        image[height - max(2, height // 10) :, width - max(2, width // 10) :],
    ]
    samples = [corner.reshape(-1, 3) for corner in corners if corner.size]
    if not samples:
        return None
    background = np.median(np.vstack(samples), axis=0)
    diff = np.linalg.norm(image.astype(np.float32) - background.astype(np.float32), axis=2)
    foreground = diff > 26.0
    ys, xs = np.where(foreground)
    if len(xs) == 0 or len(ys) == 0:
        return primary if _crop_is_plausible(primary) else None

    left = max(0, int(xs.min()) - 8)
    right = min(width, int(xs.max()) + 9)
    top = max(0, int(ys.min()) - 8)
    bottom = min(height, int(ys.max()) + 9)

    if right <= left or bottom <= top:
        return primary if _crop_is_plausible(primary) else None

    removed_area = (width * height) - ((right - left) * (bottom - top))
    removed_fraction = float(removed_area) / float(width * height)
    if removed_fraction < min_removed_fraction:
        return primary if _crop_is_plausible(primary) else None

    cropped = image[top:bottom, left:right]
    output_path = path.with_name(f"{path.stem}-cropped-solution.png")
    ok = cv2.imwrite(str(output_path), cropped)
    generic = None
    if ok:
        generic = {
            "path": str(output_path.resolve()),
            "caption": "Cropped solution",
            "solution_kind": "crop",
            "removed_fraction": removed_fraction,
            "crop_right": int(right),
            "crop_bottom": int(bottom),
            "crop_left": int(left),
            "crop_top": int(top),
            "original_width": width,
            "original_height": height,
        }

    right_bottom = _pil_right_bottom_crop_solution(image_path, min_removed_fraction=min_removed_fraction)
    return _better_crop(right_bottom, generic)


def build_side_by_side_solution(
    image_paths: Sequence[str | Path],
    output_path: str | Path,
    *,
    max_images: int = 3,
    cell_max_width: int = 420,
    gap: int = 18,
    crop_inputs: bool = False,
    target_canvas_size: tuple[int, int] | None = None,
) -> dict[str, Any] | None:
    """Build a simple 2-column composite from related screenshots."""
    prepared_paths: Sequence[str | Path] = (
        [cropped_image_path_for_merge(path) for path in image_paths[:max_images]]
        if crop_inputs
        else image_paths
    )
    pil_result = _build_side_by_side_solution_pil(
        prepared_paths,
        output_path,
        max_images=max_images,
        cell_max_width=cell_max_width,
        gap=gap,
        target_canvas_size=target_canvas_size,
    )
    if pil_result:
        return pil_result

    try:
        import cv2
        import numpy as np
    except Exception:
        return None

    decoded: list[Any] = []
    for raw_path in prepared_paths[:max_images]:
        path = Path(raw_path)
        if not path.is_file():
            continue
        image = cv2.imread(str(path))
        if image is None:
            continue
        h, w = image.shape[:2]
        if h <= 0 or w <= 0:
            continue
        scale = min(1.0, float(cell_max_width) / float(max(w, 1)))
        resized = cv2.resize(
            image,
            (max(1, int(round(w * scale))), max(1, int(round(h * scale)))),
            interpolation=cv2.INTER_AREA if scale < 1.0 else cv2.INTER_LINEAR,
        )
        framed = cv2.copyMakeBorder(resized, 2, 2, 2, 2, cv2.BORDER_CONSTANT, value=(224, 228, 233))
        decoded.append(framed)
    if len(decoded) < 2:
        return None

    if len(decoded) == 3:
        rows = [decoded]
    else:
        rows = [decoded[i : i + 2] for i in range(0, len(decoded), 2)]
    row_heights = [max(img.shape[0] for img in row) for row in rows]
    row_widths = [sum(img.shape[1] for img in row) + gap * (len(row) - 1) for row in rows]
    natural_canvas_w = max(row_widths)
    natural_canvas_h = sum(row_heights) + gap * (len(rows) - 1)
    if target_canvas_size is not None:
        canvas_w = max(natural_canvas_w, int(target_canvas_size[0] or 0))
        canvas_h = max(natural_canvas_h, int(target_canvas_size[1] or 0))
    else:
        canvas_w = natural_canvas_w
        canvas_h = natural_canvas_h
    canvas = np.full((canvas_h, canvas_w, 3), 248, dtype=np.uint8)

    y = max(0, (canvas_h - natural_canvas_h) // 2)
    for row, row_h in zip(rows, row_heights):
        row_w = sum(img.shape[1] for img in row) + gap * (len(row) - 1)
        x = max(0, (canvas_w - row_w) // 2)
        for img in row:
            top = y + max(0, (row_h - img.shape[0]) // 2)
            left = x
            bottom = top + img.shape[0]
            right = left + img.shape[1]
            canvas[top:bottom, left:right] = img
            x = right + gap
        y += row_h + gap

    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    ok = cv2.imwrite(str(out), canvas)
    if not ok:
        return None
    return {
        "path": str(out.resolve()),
        "caption": "Side-by-side solution",
        "solution_kind": "side_by_side",
        "image_count": len(decoded),
        "width": canvas_w,
        "height": canvas_h,
    }
