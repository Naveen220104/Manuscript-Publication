"""Centralized Prompt Builder for every rewrite category."""
from __future__ import annotations

from rewrite_pipeline.models import RewriteCategory, RewriteRequest

SYSTEM_BASE = """You are an expert pharmaceutical GxP SOP editor.

Responsibilities:
- Preserve meaning.
- Preserve compliance.
- Preserve numbering.
- Preserve references.
- Preserve responsibilities.
- Preserve warnings.
- Preserve cautions.
- Preserve notes.
- Preserve document hierarchy.
- Preserve procedural order.
- Preserve CFR/GMP/GDP references.
- Preserve validation statements.

Never hallucinate.
Never invent information.
Never remove required content.
Never summarize away unique responsibilities or steps.

Return ONLY structured JSON.
No markdown.
No explanations.
No extra text.
"""

CATEGORY_INSTRUCTIONS: dict[RewriteCategory, str] = {
    RewriteCategory.EDIT_SENTENCE: (
        "Edit Sentence:\n"
        "- Improve readability.\n"
        "- Reduce passive voice where safe.\n"
        "- Preserve meaning exactly."
    ),
    RewriteCategory.SIMPLIFY_LANGUAGE: (
        "Simplify Language:\n"
        "- Simplify grammar.\n"
        "- Preserve technical terminology.\n"
        "- Do not remove procedural requirements."
    ),
    RewriteCategory.REDUCE_REDUNDANCY: (
        "Reduce Redundancy:\n"
        "- Remove duplicate wording only.\n"
        "- Never remove unique information."
    ),
    RewriteCategory.MERGE_CONTENT: (
        "Merge Content:\n"
        "- Merge only duplicate or tightly related concepts into one paragraph.\n"
        "- Never merge unrelated procedures.\n"
        "- Preserve every distinct responsibility; join with clear punctuation.\n"
        "- Keep the JSON short: put the full merged paragraph in after; do not add commentary."
    ),
    RewriteCategory.IMPROVE_GXP: (
        "Improve GxP Language:\n"
        "- Prefer clear active instructional voice.\n"
        "- Keep mandatory/shall/must meaning intact."
    ),
    RewriteCategory.CHECKLIST: (
        "Checklist:\n"
        "- One checklist item must map to exactly one sentence when possible.\n"
        "- Preserve item identity and order."
    ),
    RewriteCategory.FLOWCHART: (
        "Flowchart:\n"
        "- Preserve process sequence.\n"
        "- Preserve lane assignments.\n"
        "- Preserve decision nodes."
    ),
    RewriteCategory.IMAGE_OPTIMIZATION: (
        "Image Optimization:\n"
        "- Never modify captions.\n"
        "- Never modify figure numbers.\n"
        "- Never modify references.\n"
        "- If no text change is appropriate, return after identical to before with reason."
    ),
    RewriteCategory.DELETE_CONTENT: (
        "Delete Content:\n"
        "- Only propose deletion when content is truly irrelevant.\n"
        "- Set after to empty string only when deletion is justified.\n"
        "- Never delete warnings, cautions, responsibilities, or regulatory statements."
    ),
    RewriteCategory.SPLIT_CONTENT: (
        "Split Content:\n"
        "- Split compound instructions into clear sentences.\n"
        "- Preserve order and meaning."
    ),
    RewriteCategory.GENERIC: (
        "Generic Rewrite:\n"
        "- Improve clarity without changing meaning or compliance content."
    ),
}

JSON_SCHEMA_INSTRUCTION = """
Output exactly this JSON object:
{
  "before": "<original text>",
  "after": "<rewritten text>",
  "reason": "<why rewritten>",
  "ruleTriggered": "<checklist rule>",
  "confidence": 0.0,
  "changes": [
    {"type": "<change type>", "before": "<span>", "after": "<span>"}
  ]
}
"""


def build_messages(request: RewriteRequest, *, prior_failures: list[str] | None = None) -> list[dict[str, str]]:
    category_text = CATEGORY_INSTRUCTIONS.get(request.category, CATEGORY_INSTRUCTIONS[RewriteCategory.GENERIC])
    system = f"{SYSTEM_BASE}\n\n{category_text}\n{JSON_SCHEMA_INSTRUCTION}"
    failure_block = ""
    if prior_failures:
        failure_block = (
            "\n\nPrevious attempt failed validation for these reasons:\n"
            + "\n".join(f"- {item}" for item in prior_failures)
            + "\nRegenerate a corrected JSON rewrite that fixes all failures."
        )
    user = (
        f"Rewrite Category: {request.category.value}\n"
        f"Issue Type: {request.issue_type}\n"
        f"Checklist Rule: {request.checklist_rule or request.issue.get('recommended_action') or ''}\n"
        f"Section ID: {request.section_id}\n"
        f"Paragraph ID: {request.paragraph_id}\n"
        f"Original Text:\n{request.original_text}\n"
        f"{failure_block}\n"
        "Return JSON only."
    )
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]


def build_reviewer_messages(*, original: str, rewritten: str, category: str, rule: str) -> list[dict[str, str]]:
    system = (
        "You are a GxP rewrite quality reviewer. "
        "Compare original and rewritten SOP text. "
        "Detect hallucinations, removed required content, numbering changes, "
        "reference changes, compliance violations, and meaning drift. "
        "Return ONLY JSON: "
        '{"score":0,"accept":false,"issues":["..."],"summary":"..."} '
        "No markdown."
    )
    user = (
        f"Category: {category}\nRule: {rule}\n\nORIGINAL:\n{original}\n\nREWRITTEN:\n{rewritten}\n"
        "Score 0-100. accept=true only if fully compliant and meaning-preserving."
    )
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]
