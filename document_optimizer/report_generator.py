from __future__ import annotations

import base64
import html
import json
import mimetypes
import re
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, List

REPORT_CATEGORIES: tuple[tuple[str, str], ...] = (
    ("semantic_redundancy", "Semantic redundancy"),
    ("low_information_density", "Low information density"),
    ("verbosity_wordiness", "Verbosity / wordiness"),
    ("structural_misfit", "Structural misfit"),
    ("table_padding", "Table padding"),
    ("section_level_duplication", "Section-level duplication"),
    ("merge_content", "Merge content"),
    ("over_explanation", "Over explanation"),
    ("irrelevant_content", "Irrelevant content"),
    ("repeated_definitions", "Repeated definitions"),
    ("flow_breaks", "Flow breaks / logical discontinuity"),
    ("passive_voice_overuse", "Passive voice overuse"),
    ("formatting_inefficiency", "Line spacing / blank space reduction"),
    ("image_detection", "Image optimization"),
)


def generate_reports(issues: Iterable[dict], output_dir: str | Path, metadata: dict[str, Any] | None = None) -> dict:
    output_path = Path(output_dir)
    output_path.mkdir(parents=True, exist_ok=True)

    issue_list = sorted(
        list(issues),
        key=lambda issue: (
            int(issue.get("page_number", 0) or 0),
            int(issue.get("line_number", 0) or 0),
            int(issue.get("paragraph_number", 0) or 0),
            str(issue.get("issue_type", "")),
        ),
    )

    json_path = output_path / "report.json"
    html_path = output_path / "report.html"

    json_path.write_text(json.dumps(issue_list, indent=2, ensure_ascii=False), encoding="utf-8")
    html_path.write_text(_build_html(issue_list, metadata or {}), encoding="utf-8")

    return {
        "json_path": str(json_path),
        "html_path": str(html_path),
        "issue_count": len(issue_list),
        "issue_counts": dict(Counter(issue.get("issue_type", "unknown") for issue in issue_list)),
        "category_counts": _category_counts(issue_list),
    }


def build_report_html(issues: Iterable[dict], metadata: dict[str, Any] | None = None) -> str:
    issue_list = sorted(
        list(issues),
        key=lambda issue: (
            int(issue.get("page_number", 0) or 0),
            int(issue.get("line_number", 0) or 0),
            int(issue.get("paragraph_number", 0) or 0),
            str(issue.get("issue_type", "")),
        ),
    )
    return _build_html(issue_list, metadata or {})


def _build_html(issues: List[dict], metadata: dict[str, Any]) -> str:
    counts = Counter(issue.get("issue_type", "unknown") for issue in issues)
    rows = "\n".join(_issue_card(issue, index) for index, issue in enumerate(issues, start=1))
    if not rows:
        rows = '<section class="empty">No optimization issues were found.</section>'

    count_cards = _category_count_cards(counts)
    generated = datetime.now().strftime("%Y-%m-%d %H:%M")
    document_name = str(metadata.get("filename", "")).strip() or "Document"
    total_pages = int(metadata.get("page_count", 0) or 0)
    total_paragraphs = int(metadata.get("paragraph_count", 0) or 0)
    total_lines = int(metadata.get("total_lines", 0) or 0)
    detail_items = [
        f"<div class=\"detail\"><strong>Document:</strong> {html.escape(document_name)}</div>",
        f"<div class=\"detail\"><strong>Total pages:</strong> {total_pages}</div>",
        f"<div class=\"detail\"><strong>Total paragraphs:</strong> {total_paragraphs}</div>",
    ]
    selected_count = int(metadata.get("selected_count", 0) or 0)
    if selected_count:
        detail_items.append(f"<div class=\"detail\"><strong>Selected issues:</strong> {selected_count}</div>")
    if total_lines:
        detail_items.append(f"<div class=\"detail\"><strong>Total lines:</strong> {total_lines}</div>")
    details_block = "\n".join(detail_items)

    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Document Optimizer Checklist</title>
  <style>
    :root {{
      --bg: #f6f8fb;
      --ink: #172033;
      --muted: #617089;
      --line: #dce3ee;
      --panel: #ffffff;
      --duplicate: #b91c1c;
      --verbose: #b45309;
      --passive: #6d28d9;
      --table: #047857;
      --fragment: #0369a1;
      --format: #9333ea;
      --annex: #be123c;
      --image: #0f766e;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      background: var(--bg);
      color: var(--ink);
      font-family: Arial, Helvetica, sans-serif;
      line-height: 1.5;
    }}
    header {{
      padding: 28px max(24px, 6vw);
      background: #ffffff;
      border-bottom: 1px solid var(--line);
    }}
    h1 {{ margin: 0 0 6px; font-size: 30px; letter-spacing: 0; }}
    .sub {{ color: var(--muted); }}
    .details {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
      gap: 10px;
      margin-top: 16px;
    }}
    .detail {{
      padding: 12px 14px;
      background: #f9fbfe;
      border: 1px solid var(--line);
      border-radius: 8px;
    }}
    .metrics {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
      gap: 12px;
      padding: 18px max(24px, 6vw);
    }}
    .metric {{
      background: var(--panel);
      border: 1px solid var(--line);
      border-radius: 8px;
      padding: 14px;
      display: flex;
      justify-content: space-between;
      gap: 12px;
    }}
    main {{
      padding: 0 max(24px, 6vw) 36px;
      display: grid;
      gap: 12px;
    }}
    .issue {{
      background: var(--panel);
      border: 1px solid var(--line);
      border-left: 7px solid var(--muted);
      border-radius: 8px;
      padding: 16px;
    }}
    .issue-grid {{
      display: grid;
      grid-template-columns: repeat(2, minmax(320px, 1fr));
      gap: 16px;
      align-items: stretch;
    }}
    .issue-column,
    .solution-column {{
      min-width: 0;
    }}
    .issue-column {{
      height: 100%;
      padding: 12px;
      border: 1px solid var(--line);
      border-radius: 8px;
      background: #f9fbfe;
    }}
    .panel-title {{
      font-size: 12px;
      font-weight: 700;
      letter-spacing: .04em;
      text-transform: uppercase;
      color: var(--muted);
      margin-bottom: 8px;
    }}
    .duplicate_paragraph,
    .semantic_redundancy,
    .section_level_duplication,
    .merge_content {{ border-left-color: var(--duplicate); }}
    .verbose_sentence,
    .verbosity_wordiness,
    .low_information_density,
    .passive_voice {{ border-left-color: var(--verbose); }}
    .passive_voice {{ border-left-color: var(--passive); }}
    .table_candidate,
    .table_or_list_candidate,
    .repeated_list,
    .structural_misfit {{ border-left-color: var(--table); }}
    .fragmented_section,
    .deep_heading_structure {{ border-left-color: var(--fragment); }}
    .formatting_inefficiency {{ border-left-color: var(--format); }}
    .image_detection {{ border-left-color: var(--image); }}
    .annex_misuse {{ border-left-color: var(--annex); }}
    .topline {{
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      margin-bottom: 10px;
    }}
    .type {{ font-weight: 700; }}
    .loc {{ color: var(--muted); font-size: 14px; }}
    blockquote {{
      margin: 10px 0;
      padding: 10px 12px;
      background: #ffffff;
      border: 1px solid var(--line);
      border-radius: 8px;
    }}
    .action {{ margin-top: 8px; font-weight: 600; }}
    .meta {{ margin-top: 8px; }}
    .solution {{
      height: 100%;
      margin-top: 0;
      padding: 12px;
      border: 1px solid #bfdbfe;
      border-radius: 8px;
      background: #eff6ff;
    }}
    .solution-title {{
      font-weight: 700;
      margin-bottom: 6px;
      color: #1d4ed8;
    }}
    .solution-text {{
      white-space: pre-wrap;
    }}
    .evidence-points {{
      margin: 10px 0 0;
      padding-left: 20px;
    }}
    .evidence-points li {{
      margin: 7px 0;
    }}
    .no-solution {{
      color: var(--muted);
      font-style: italic;
    }}
    @media (max-width: 860px) {{
      .issue-grid {{
        grid-template-columns: 1fr;
      }}
    }}
    .empty {{
      background: var(--panel);
      border: 1px solid var(--line);
      border-radius: 8px;
      padding: 22px;
    }}
    .image-grid {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
      gap: 12px;
      margin-top: 10px;
    }}
    .image-grid figure {{
      margin: 0;
      border: 1px solid var(--line);
      border-radius: 8px;
      background: #f9fbfe;
      padding: 10px;
    }}
    .image-grid img {{
      width: 100%;
      height: auto;
      display: block;
      border-radius: 6px;
    }}
    .image-grid figcaption {{
      margin-top: 8px;
      color: var(--muted);
      font-size: 13px;
    }}
  </style>
</head>
<body>
  <header>
    <h1>Document Optimizer Checklist</h1>
    <div class="sub">{len(issues)} issue(s), sorted by page number. Generated {html.escape(generated)}.</div>
    <section class="details">{details_block}</section>
  </header>
  <section class="metrics">{count_cards or '<div class="metric"><span>Total issues</span><strong>0</strong></div>'}</section>
  <main>{rows}</main>
</body>
</html>"""


def _issue_card(issue: dict, index: int) -> str:
    issue_type = str(issue.get("issue_type", "unknown"))
    duplicate = issue.get("duplicate_of") or {}
    duplicate_block = ""
    if issue_type in {"duplicate_paragraph", "semantic_redundancy", "section_level_duplication"} and duplicate.get("text"):
        similarity = _format_similarity(issue.get("similarity"))
        duplicate_block = f"""
  <blockquote>Compared text: {html.escape(str(duplicate.get('text', '')))}</blockquote>
  <div class="action">Similarity: {html.escape(similarity or "-")}</div>"""
    evidence_images_block = _images_block(issue.get("evidence_images") or [], "Evidence images")
    solution_images_block = _images_block(issue.get("solution_images") or [], "Suggested solution images")
    solution_block = _solution_block(issue)
    evidence_block = _evidence_block(issue)
    spacing_subtype_block = ""
    next_context_block = ""
    location_text = _issue_location_text(issue)
    if issue_type == "formatting_inefficiency":
        spacing_subtype_block = f"""
  <div class="meta"><strong>Spacing subtype:</strong> {html.escape(_spacing_subtype_label(issue))}</div>"""
    return f"""<article class="issue {html.escape(issue_type)}">
  <div class="topline">
    <div class="type">{index}. {html.escape(str(issue.get('category_title') or _label(issue_type)))}</div>
    <div class="loc">{html.escape(location_text)}</div>
  </div>
  <div class="issue-grid">
    <section class="issue-column">
      <div class="panel-title">Issue with page and line</div>
      <div class="meta"><strong>Detected issue:</strong> {html.escape(str(issue.get('issue_name') or _label(issue_type)))}</div>
      {spacing_subtype_block}
      <div class="meta"><strong>Evidence location:</strong> {html.escape(location_text)}</div>
      {evidence_block}
      {next_context_block}
      {duplicate_block}
      {evidence_images_block}
    </section>
    <section class="solution-column">
      <div class="panel-title">Solution</div>
      {solution_block}
      {solution_images_block}
    </section>
  </div>
</article>"""


def _label(value: str) -> str:
    return value.replace("_", " ").title()


def _evidence_block(issue: dict) -> str:
    text = str(issue.get("original_text", "") or "")
    if str(issue.get("issue_type", "") or "") == "merge_content":
        points = _merge_content_points(text)
        if len(points) > 1:
            items = "\n".join(f"<li>{html.escape(point)}</li>" for point in points)
            return f"<blockquote><ol class=\"evidence-points\">{items}</ol></blockquote>"
    return f"<blockquote>{html.escape(text)}</blockquote>"


def _merge_content_points(text: str) -> list[str]:
    normalized = str(text or "").strip()
    if not normalized:
        return []
    marker_matches = list(re.finditer(r"(?:(?<=^)|(?<=\s))(?:[a-z]|\d+)[.)]\s+(?=[A-Z])", normalized, flags=re.IGNORECASE))
    if len(marker_matches) > 1:
        points: list[str] = []
        for index, match in enumerate(marker_matches):
            start = match.end()
            end = marker_matches[index + 1].start() if index + 1 < len(marker_matches) else len(normalized)
            point = normalized[start:end].strip(" -;\n\t")
            if point:
                points.append(point)
        if len(points) > 1:
            return points
    lines = [line.strip(" -;\t") for line in normalized.splitlines() if line.strip()]
    return lines if len(lines) > 1 else [normalized]


def _issue_location_text(issue: dict) -> str:
    page = issue.get("page_number") or "-"
    paragraph = issue.get("paragraph_number") or "-"
    start_line = issue.get("line_number") or "-"
    end_line = issue.get("line_end_number") or start_line
    line_text = f"Line {start_line}" if str(start_line) == str(end_line) else f"Lines {start_line}-{end_line}"
    citation = str(issue.get("citation", "") or "").strip()
    if citation:
        return citation
    return f"Page {page}, {line_text}, paragraph {paragraph}"


def _solution_block(issue: dict) -> str:
    review = issue.get("llm_review") or issue.get("auto_llm_review") or {}
    if not isinstance(review, dict):
        review = {}
    solution = _first_text(
        issue.get("rewritten_text"),
        issue.get("final_solution"),
        review.get("final_solution"),
        review.get("rewritten_text"),
        review.get("suggested_text"),
        review.get("solution"),
    )
    score = _first_text(
        review.get("optimization_percentage"),
        review.get("issue_optimization_score"),
        issue.get("optimization_percentage"),
    )
    metrics = ""
    if score:
        metrics = f'<div class="meta"><strong>LLM optimization:</strong> {html.escape(score)}</div>'
    if not solution:
        return """
  <div class="solution">
    <div class="solution-title">LLM rewrite solution</div>
    <div class="solution-text no-solution">No LLM rewrite has been generated for this issue in the application yet.</div>
  </div>"""
    return f"""
  <div class="solution">
    <div class="solution-title">LLM rewrite solution</div>
    <div class="solution-text">{html.escape(solution)}</div>
    {metrics}
  </div>"""


def _first_text(*values: Any) -> str:
    for value in values:
        if value is None:
            continue
        text = str(value).strip()
        if text:
            return text
    return ""


def _spacing_subtype_label(issue: dict) -> str:
    label = str(issue.get("spacing_subtype_label", "") or "").strip()
    if label:
        return label
    kind = str(issue.get("spacing_issue_kind", "") or "").strip()
    if kind == "section_block_gap":
        return "Section gap"
    if kind == "bottom_page_space":
        return "Bottom page space"
    return "Manual/blank paragraph spacing"


def _category_counts(issues: list[dict]) -> dict[str, int]:
    counts = Counter(str(issue.get("issue_type", "unknown") or "unknown") for issue in issues)
    category_counts = {key: int(counts.get(key, 0)) for key, _label_text in REPORT_CATEGORIES}
    for key, value in sorted(counts.items()):
        category_counts.setdefault(key, int(value))
    return category_counts


def _category_count_cards(counts: Counter) -> str:
    seen: set[str] = set()
    cards: list[str] = []
    for key, label_text in REPORT_CATEGORIES:
        seen.add(key)
        cards.append(
            f'<div class="metric"><span>{html.escape(label_text)}</span><strong>{int(counts.get(key, 0))}</strong></div>'
        )
    for key, value in sorted(counts.items()):
        if key in seen:
            continue
        cards.append(
            f'<div class="metric"><span>{html.escape(_label(str(key)))}</span><strong>{int(value)}</strong></div>'
        )
    return "\n".join(cards)


def _format_similarity(value: object) -> str:
    try:
        score = float(value)
    except (TypeError, ValueError):
        return ""
    if score >= 0.9995:
        return "100%"
    return f"{score * 100:.1f}%"


def _images_block(images: list[dict], title: str) -> str:
    usable = [image for image in images if isinstance(image, dict) and str(image.get("url", "") or image.get("path", "")).strip()]
    if not usable:
        return ""
    items = []
    for index, image in enumerate(usable, start=1):
        src = _image_src(image)
        if not src:
            continue
        caption = str(image.get("caption", "") or f"Image {index}").strip()
        items.append(
            f'<figure><img src="{html.escape(src)}" alt="{html.escape(caption)}"><figcaption>{html.escape(caption)}</figcaption></figure>'
        )
    if not items:
        return ""
    return f"""
  <div class="meta"><strong>{html.escape(title)}:</strong></div>
  <div class="image-grid">{''.join(items)}</div>"""


def _image_src(image: dict) -> str:
    url = str(image.get("url", "") or "").strip()
    if url:
        return url
    raw_path = str(image.get("path", "") or "").strip()
    if not raw_path:
        return ""
    path = Path(raw_path)
    if path.is_file():
        mime_type = mimetypes.guess_type(path.name)[0] or "image/png"
        try:
            encoded = base64.b64encode(path.read_bytes()).decode("ascii")
        except Exception:
            return raw_path
        return f"data:{mime_type};base64,{encoded}"
    return raw_path
