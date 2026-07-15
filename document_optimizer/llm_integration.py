from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sys
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse
from urllib import error as urllib_error
from urllib import request as urllib_request
from typing import Any

from analyzer import ISSUE_CATALOG

logger = logging.getLogger(__name__)

SUPPORTED_ISSUE_TYPES = set(ISSUE_CATALOG)
HUGE_PARAGRAPH_WORD_THRESHOLD = 120
HUGE_PARAGRAPH_TARGET_REDUCTION_PERCENT = 50
MERGE_CONTENT_TARGET_WORD_REDUCTION_PERCENT = 35

MERGE_PARAGRAPH_SYSTEM_RULES = (
    "For merge_content or merge_paragraphs when combining adjacent full paragraphs, merge them into one coherent paragraph. "
    "Preserve EVERY responsibility, regulatory statement, action, requirement, role, object, and qualifier from the source. "
    "Do NOT summarize, shorten, omit, or paraphrase away required information. "
    "Do NOT remove paragraphs' substantive content. "
    "Remove ONLY exact duplicate wording or repeated phrases. "
    "The merged output must contain at least 85% of the meaningful terms from the combined source. "
    "Improve readability by joining sentences smoothly, not by deleting content."
)

MERGE_POINT_SYSTEM_RULES = (
    "For merge_content short bullet or numbered micro-points within one passage, combine all flagged points into one instruction. "
    "Preserve every action, object, field, button, and result from every source line. "
    "Do not drop later points; remove only duplicate wording."
)


class LLMReviewError(RuntimeError):
    pass


ENV_PATH = Path(__file__).resolve().parent.parent / ".env"


def llm_capabilities() -> dict[str, Any]:
    return {
        "provider_mode": "openai_compatible_or_azure",
        "review_mode": "final_solution_and_optimization_percentage_only",
        "supported_issue_types": sorted(SUPPORTED_ISSUE_TYPES),
        "required_fields": ["api_base_url", "model"],
    }


async def generate_llm_review(issue: dict[str, Any], llm_config: dict[str, Any]) -> dict[str, Any]:
    issue_type = str(issue.get("issue_type", ""))
    if issue_type not in SUPPORTED_ISSUE_TYPES:
        raise LLMReviewError(f"LLM review is not configured for issue type '{issue_type}'.")

    api_base_url = str(llm_config.get("api_base_url", "")).strip()
    api_key = str(llm_config.get("api_key", "")).strip()
    model = str(llm_config.get("model", "")).strip()

    if not api_base_url or not api_key or not model:
        raise LLMReviewError("LLM configuration requires api_base_url, api_key, and model.")

    endpoint = _chat_completions_endpoint(api_base_url)
    paragraph_merge = _issue_uses_paragraph_merge(issue)
    optimization_type = "merge_paragraphs" if paragraph_merge else issue_type
    system_prompt = _system_prompt_for_issue(issue)
    user_prompt = _review_prompt_text(issue)
    source_word_count = _word_count(str(issue.get("original_text", "") or ""))
    max_completion_tokens = min(1600, max(450, int(source_word_count * 10)))

    logger.info(
        "Optimization pipeline: chars source=%s system=%s user=%s max_completion_tokens=%s temperature=%s",
        len(str(issue.get("original_text", "") or "")),
        len(system_prompt),
        len(user_prompt),
        int(llm_config.get("max_completion_tokens", max_completion_tokens) or max_completion_tokens),
        float(llm_config.get("temperature", 0.2) or 0.2),
    )

    logger.info(
        "Optimization pipeline: type=%s issue_id=%s paragraph_merge=%s",
        optimization_type,
        issue.get("id") or issue.get("issue_id"),
        paragraph_merge,
    )
    logger.info("Optimization pipeline: prompt sent to LLM:\n%s", user_prompt[:4000])

    payload = {
        "messages": [
            {
                "role": "system",
                "content": system_prompt,
            },
            {
                "role": "user",
                "content": user_prompt,
            },
        ],
        "temperature": float(llm_config.get("temperature", 0.2) or 0.2),
        "max_completion_tokens": int(llm_config.get("max_completion_tokens", max_completion_tokens) or max_completion_tokens),
    }
    if not _is_azure_openai_endpoint(endpoint):
        payload["model"] = model

    headers = _request_headers(endpoint, api_key)

    data = await asyncio.to_thread(_post_json, endpoint, headers, payload)
    content = _extract_message_content(data)
    logger.info("Optimization pipeline: LLM raw response:\n%s", str(content)[:4000])
    parsed = _parse_json_response(content, issue)
    logger.info(
        "Optimization pipeline: parsed optimization text:\n%s",
        str(parsed.get("final_solution") or "")[:4000],
    )
    parsed["issue_type"] = issue_type
    parsed["provider"] = endpoint
    parsed["model"] = model
    return parsed


async def generate_text_response(
    messages: list[dict[str, Any]],
    llm_config: dict[str, Any],
    *,
    max_completion_tokens: int = 300,
    timeout_seconds: int = 60,
) -> dict[str, Any]:
    api_base_url = str(llm_config.get("api_base_url", "")).strip()
    api_key = str(llm_config.get("api_key", "")).strip()
    model = str(llm_config.get("model", "")).strip()

    if not api_base_url or not api_key or not model:
        raise LLMReviewError("LLM configuration requires api_base_url, api_key, and model.")

    endpoint = _chat_completions_endpoint(api_base_url)
    token_budget = max(256, int(max_completion_tokens or 300))
    is_azure = _is_azure_openai_endpoint(endpoint)
    payload: dict[str, Any] = {
        "messages": messages,
        "max_completion_tokens": token_budget,
    }
    # Older OpenAI-compatible gateways still expect max_tokens.
    if not is_azure:
        payload["max_tokens"] = token_budget
        payload["model"] = model

    headers = _request_headers(endpoint, api_key)
    try:
        data = await asyncio.to_thread(
            _post_json,
            endpoint,
            headers,
            payload,
            timeout_seconds,
        )
    except LLMReviewError as exc:
        # Retry with the alternate token field if the gateway rejects one of them.
        message = str(exc).lower()
        if "max_tokens" in message or "max_completion_tokens" in message:
            retry_payload: dict[str, Any] = {"messages": messages}
            if is_azure or "max_completion_tokens" not in message:
                retry_payload["max_completion_tokens"] = token_budget
            else:
                retry_payload["max_tokens"] = token_budget
            if not is_azure:
                retry_payload["model"] = model
            data = await asyncio.to_thread(
                _post_json,
                endpoint,
                headers,
                retry_payload,
                timeout_seconds,
            )
        else:
            raise
    return {
        "endpoint": endpoint,
        "model": model,
        "raw": data,
        "text": _extract_message_content(data),
    }


async def preview_issue_reviews(
    issues: list[dict[str, Any]],
    llm_config: dict[str, Any],
    *,
    limit: int = 3,
) -> list[dict[str, Any]]:
    if not issues or limit <= 0:
        return issues

    for issue in issues[limit:]:
        issue.setdefault("auto_llm_review", None)

    semaphore = asyncio.Semaphore(2)

    async def enrich(issue: dict[str, Any]) -> None:
        async with semaphore:
            try:
                issue["auto_llm_review"] = await generate_llm_review(issue, llm_config)
            except Exception as exc:
                issue["auto_llm_review_error"] = str(exc)

    await asyncio.gather(*(enrich(issue) for issue in issues[:limit]))
    return issues


def load_env_file(path: Path = ENV_PATH) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.exists():
        return values

    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        cleaned = value.strip().strip('"').strip("'")
        values[key.strip()] = cleaned
        os.environ.setdefault(key.strip(), cleaned)
    return values


def settings_llm_config() -> dict[str, Any]:
    """Resolve LLM settings from persisted system configuration."""
    try:
        backend_root = Path(__file__).resolve().parent.parent
        backend_root_str = str(backend_root)
        if backend_root_str not in sys.path:
            sys.path.insert(0, backend_root_str)
        from services.llm_config_service import get_llm_config_service

        return get_llm_config_service().to_optimizer_config()
    except Exception:
        return {}


def azure_env_llm_config(path: Path = ENV_PATH) -> dict[str, Any]:
    """Deprecated: use system settings. Kept for backward-compatible imports."""
    return settings_llm_config()


def _issue_uses_paragraph_merge(issue: dict[str, Any]) -> bool:
    from rewrite_engine.merge_paragraphs import is_paragraph_level_merge_issue

    issue_type = str(issue.get("issue_type", "") or "")
    if issue_type not in {"merge_content", "section_level_duplication", "semantic_redundancy", "repeated_definitions"}:
        return False

    original = str(issue.get("original_text") or "")
    paragraph_texts = [part.strip() for part in re.split(r"\n{2,}", original) if part.strip()]
    if len(paragraph_texts) < 2:
        paragraph_texts = [line.strip() for line in original.splitlines() if line.strip()]
    return is_paragraph_level_merge_issue(issue, paragraph_texts)


def _system_prompt_for_issue(issue: dict[str, Any]) -> str:
    paragraph_merge = _issue_uses_paragraph_merge(issue)
    if paragraph_merge:
        merge_rules = MERGE_PARAGRAPH_SYSTEM_RULES
    else:
        merge_rules = (
            f"{MERGE_POINT_SYSTEM_RULES} "
            f"For short micro-point merge_content, you may reduce word count by about "
            f"{MERGE_CONTENT_TARGET_WORD_REDUCTION_PERCENT}% when every action and object is preserved."
        )

    return (
        "You are an expert in optimizing pharma and regulatory documents. "
        "You are receiving an issue that has already been detected by an independent analysis pipeline. "
        "Do not re-detect issues or invent new issue categories. "
        "Generate a clearer improvement based on the selected category only. "
        "Preserve the original compliance meaning and intent. "
        "Be section-aware: similar wording in different sections must not be merged unless the section purpose, audience, and compliance role are materially the same. "
        "If similar text belongs in different sections for valid structural reasons, keep the section separation and optimize only the current content. "
        "For semantic_redundancy only, use the section context of both compared sentences before deciding. "
        "If both sentences belong to the same section and are duplicates, explain briefly why they can be merged and rewrite BOTH into one merged final solution. "
        "If the two sentences belong to different sections or different section purpose, keep them separate and rewrite BOTH sentences separately in section-appropriate form. "
        "In that different-section case, each rewritten sentence should be shorter than its source when possible, and the combined rewrite should be shorter than the combined source unless compliance meaning would be lost. "
        "In that different-section case, final_solution must contain exactly two labeled lines: "
        "'Sentence A Rewrite: ...' and 'Sentence B Rewrite: ...'. "
        f"{merge_rules} "
        "Return JSON only with keys: final_solution, optimization_percentage, and reason. "
        "final_solution must contain the optimized text only. "
        "optimization_percentage must be an integer percentage from 0 to 100 where higher means stronger optimization quality for this issue. "
        "For paragraph merges, higher scores reflect improved readability while preserving all substantive content, not word-count reduction. "
        "reason must be used only for semantic_redundancy and must briefly explain whether the two sentences were merged or kept separate based on section context. "
        "Do not include justification, explanation, merge notes, section notes, or any extra keys."
    )


def _review_prompt_payload(issue: dict[str, Any]) -> dict[str, Any]:
    issue_type = str(issue.get("issue_type", "") or "")
    section_context = issue.get("section_context") or {}
    duplicate_of = issue.get("duplicate_of") or {}
    duplicate_section_context = duplicate_of.get("section_context") or {}
    source_text = _semantic_metric_source_text(issue) if issue_type == "semantic_redundancy" else str(issue.get("original_text", "") or "")
    source_word_count = _word_count(source_text)
    paragraph_merge = _issue_uses_paragraph_merge(issue)
    return {
        "goal": (
            "Merge adjacent paragraphs into one coherent paragraph while preserving every responsibility, regulatory statement, and action."
            if paragraph_merge
            else "Rewrite the flagged content according to the selected category without losing the original intent."
        ),
        "category": issue.get("category_title"),
        "category_description": issue.get("category_description"),
        "issue_type": issue.get("issue_type"),
        "paragraph_merge": paragraph_merge,
        "rewrite_instruction": _rewrite_instruction_for_issue(issue),
        "optimization_goal": _optimization_goal_for_issue(issue),
        "location": {
            "page_number": issue.get("page_number"),
            "line_number": issue.get("line_number"),
            "paragraph_number": issue.get("paragraph_number"),
        },
        "original_text": issue.get("original_text"),
        "recommended_action": issue.get("recommended_action"),
        "detection_steps": issue.get("detection_steps"),
        "merge_content_kind": issue.get("merge_content_kind"),
        "short_bullet_count": issue.get("short_bullet_count"),
        "surrounding_context": issue.get("surrounding_context"),
        "section_context": section_context,
        "duplicate_of": duplicate_of,
        "same_section_candidate": _same_section_candidate(section_context, duplicate_section_context),
        "source_word_count": source_word_count,
        "compression_target_instruction": _compression_target_instruction(source_word_count, issue),
    }


def _review_prompt_text(issue: dict[str, Any]) -> str:
    payload = _review_prompt_payload(issue)
    context_parts = [
        f"Category: {payload.get('category') or '-'}",
        f"Category description: {payload.get('category_description') or '-'}",
        f"Rewrite focus: {payload.get('rewrite_instruction') or '-'}",
        f"Optimization goal: {payload.get('optimization_goal') or '-'}",
        f"Recommended action: {payload.get('recommended_action') or '-'}",
        f"Detection steps: {', '.join(payload.get('detection_steps') or []) or '-'}",
        f"Merge content kind: {payload.get('merge_content_kind') or '-'}",
        f"Short points detected: {payload.get('short_bullet_count') or 0}",
        f"Same section candidate: {'Yes' if payload.get('same_section_candidate') else 'No'}",
        f"Source word count: {payload.get('source_word_count') or 0}",
        f"Compression target: {payload.get('compression_target_instruction') or 'Keep shorter than source whenever safely possible.'}",
    ]
    duplicate = payload.get("duplicate_of") or {}
    surrounding_context = payload.get("surrounding_context") or {}
    section_context = payload.get("section_context") or {}
    duplicate_section_context = duplicate.get("section_context") or {}
    evidence = str(payload.get("original_text") or "").strip()
    if duplicate.get("text"):
        evidence = f"Sentence A: {evidence}\nSentence B: {duplicate.get('text')}"

    nearby_context = "\n".join(
        [
            f"Previous paragraph: {surrounding_context.get('previous_paragraph') or '-'}",
            f"Current paragraph: {surrounding_context.get('current_paragraph') or evidence or '-'}",
            f"Next paragraph: {surrounding_context.get('next_paragraph') or '-'}",
            f"Page context: {surrounding_context.get('page_context') or '-'}",
        ]
    )

    section_context_text = "\n".join(
        [
            f"Current section: {section_context.get('current_section') or '-'}",
            f"Section path: {section_context.get('section_path') or '-'}",
            f"Next section: {section_context.get('next_section') or '-'}",
            f"Section excerpt: {section_context.get('section_excerpt') or '-'}",
        ]
    )

    duplicate_section_text = ""
    if duplicate:
        duplicate_section_text = "\nCompared item section context:\n" + "\n".join(
            [
                f"Compared section: {duplicate_section_context.get('current_section') or '-'}",
                f"Compared section path: {duplicate_section_context.get('section_path') or '-'}",
                f"Compared next section: {duplicate_section_context.get('next_section') or '-'}",
                f"Compared section excerpt: {duplicate_section_context.get('section_excerpt') or '-'}",
            ]
        )

    external_evidence = str(issue.get("external_evidence") or "").strip()
    evidence_block = f"\n\nRetrieved External Evidence from RAG Builder:\n{external_evidence}" if external_evidence else ""

    paragraph_merge = bool(payload.get("paragraph_merge"))
    merge_instruction = (
        "2d. If Issue Type is merge_content and the evidence contains multiple full adjacent paragraphs, merge them into ONE coherent paragraph. "
        "Preserve EVERY responsibility, regulatory statement, action, requirement, role, object, and qualifier from every source paragraph. "
        "Do NOT summarize, shorten, omit, or paraphrase away required information. "
        "Do NOT remove paragraphs' substantive content. "
        "Remove ONLY exact duplicate wording or repeated phrases. "
        "Improve readability by joining sentences smoothly, not by deleting content.\n"
        "2d-i. For paragraph-level merge_content, never use 'Sentence A Rewrite' or 'Sentence B Rewrite' labels.\n"
        if paragraph_merge
        else (
            "2d. If Issue Type is merge_content, combine all evidence lines into exactly ONE point. "
            "Keep only the first applicable procedure number if numbering is needed, remove later point numbers, "
            "and join the actions into one concise instruction. "
            "Preserve every action, object, field, button, and result from every source line. "
            "Do not output a list, separate lines, multiple numbered steps, or only the first source line.\n"
            "2d-i. For micro-point merge_content, never use 'Sentence A Rewrite' or 'Sentence B Rewrite' labels; "
            "those labels are only allowed for semantic_redundancy.\n"
        )
    )

    return (
        "You are an expert in optimizing pharma and regulatory documents.\n\n"
        "Your task is to analyze the given issue and generate a clear, concise improvement.\n"
        "Use the nearby document context and section context to understand meaning, references, section purpose, and responsibility before rewriting.\n"
        "Do not recommend merging two items just because they sound similar. Merge only when the compared content serves the same section purpose and can safely become one authoritative statement.\n\n"
        f"Issue Type: {payload.get('issue_type') or '-'}\n"
        f"Severity: {issue.get('severity') or '-'}\n\n"
        "Context:\n"
        + "\n".join(context_parts)
        + "\n\nNearby document context:\n"
        + nearby_context
        + "\n\nSection context:\n"
        + section_context_text
        + duplicate_section_text
        + "\n\nEvidence:\n"
        + (evidence or "-")
        + evidence_block
        + "\n\nInstructions:\n"
        "1. Understand the issue based on the evidence.\n"
        "1a. Use previous and next paragraph context when needed to resolve pronouns, references, or procedural meaning.\n"
        "1b. Check whether the item belongs to a distinct section purpose before proposing merge or removal.\n"
        "2. Improve the content while preserving the original meaning.\n"
        "2a. If Issue Type is semantic_redundancy and both sentences belong to the same section, rewrite BOTH sentences into one merged final solution that covers the full shared meaning.\n"
        "2b. If Issue Type is semantic_redundancy and the two sentences belong to different sections or different section purpose, keep them separate and rewrite BOTH sentences separately inside final_solution.\n"
        "2b-i. In that different-section case, final_solution must be exactly two labeled lines in this format:\n"
        "Sentence A Rewrite: <rewritten A>\n"
        "Sentence B Rewrite: <rewritten B>\n"
        "2b-ii. In that different-section case, shorten both rewrites so the combined rewritten wording is shorter than the combined source wording whenever compliance meaning can still be preserved.\n"
        "2c. In the same-section semantic_redundancy case, do not keep only one sentence verbatim unless it already fully covers both sentences.\n"
        + merge_instruction
        + "2e. If Issue Type is verbosity_wordiness, the rewrite must reduce word count. Remove filler, repeated phrasing, weak setup words, and unnecessary passive wording while preserving required facts, identifiers, values, actions, and compliance meaning.\n"
        "3. Reduce redundancy, verbosity, or structural inefficiency without dropping required compliance content.\n"
        f"4. {_compression_target_instruction(int(payload.get('source_word_count') or 0), issue)}\n"
        "5. Use clear, direct, and professional language.\n"
        "6. Do NOT change compliance meaning or intent.\n\n"
        + _output_format_instructions(payload.get("issue_type") or "")
    )


def _rewrite_instruction_for_issue(issue: dict[str, Any]) -> str:
    issue_type = str(issue.get("issue_type", "") or "")
    if issue_type == "merge_content" and _issue_uses_paragraph_merge(issue):
        return (
            "Merge adjacent paragraphs into one coherent paragraph. "
            "Preserve EVERY responsibility, regulatory statement, action, requirement, role, object, and qualifier. "
            "Do NOT summarize, shorten, omit, or paraphrase away required information. "
            "Remove ONLY exact duplicate wording. "
            "Improve readability by joining sentences smoothly."
        )
    return _rewrite_instruction_for_issue_type(issue_type)


def _rewrite_instruction_for_issue_type(issue_type: str) -> str:
    instructions = {
        "semantic_redundancy": (
            "Keep one authoritative version of the repeated content. "
            "If two sentences differ slightly, produce one merged sentence with the same intent."
        ),
        "low_information_density": (
            "Compress the text into a shorter version with fewer words while preserving every required fact, entity, and action."
        ),
        "verbosity_wordiness": (
            "Rewrite the sentence in a shorter, clearer form with at least 40% word reduction whenever compliance meaning can still be preserved. "
            "Remove filler wording, duplicated phrasing, weak setup words, and unnecessary passive wording. "
            "Preserve every required fact, identifier, value, action, and compliance meaning."
        ),
        "structural_misfit": (
            "Rewrite the content into a clearer structure such as bullets or a compact table-like layout, but keep the result shorter and more compact than the source evidence whenever the meaning can still be preserved."
        ),
        "section_level_duplication": (
            "Rewrite overlapping sections into one consolidated section with one clear purpose and no repeated explanation."
        ),
        "merge_content": (
            "Merge every flagged short bullet, numbered line, or fragmented point into exactly one concise point. "
            "If the source uses procedure numbering, keep only the first number and fold the later actions into that same point. "
            f"Reduce word count by at least {MERGE_CONTENT_TARGET_WORD_REDUCTION_PERCENT}% and reduce the line count versus the source. "
            "Do not delete later points; preserve all actions and required objects."
        ),
        "over_explanation": (
            "Reduce the explanation to the minimum detail needed for the concept and task while keeping the meaning intact."
        ),
        "irrelevant_content": (
            "Remove, minimize, or relocate content that does not directly support the document goal."
        ),
        "repeated_definitions": (
            "Keep one concise authoritative definition and rewrite duplicate definitions as a shorter cross-reference or retained unique variant."
        ),
        "flow_breaks": (
            "Rewrite or reorder the content so the topic sequence flows logically without forcing later repetition."
        ),
        "passive_voice_overuse": (
            "Rewrite passive constructions into direct active voice with the actor named clearly."
        ),
        "sequential_images_layout": (
            "Recommend that the related images can be kept side by side when readability is preserved, keeping their order and captions clear."
        ),
        "formatting_inefficiency": (
            "Tighten line spacing, remove unnecessary blank lines or manual breaks, and combine short standalone lines only where the content can safely remain readable and compliant."
        ),
    }
    return instructions.get(issue_type, "Rewrite the content clearly while preserving the original intent.")


def _optimization_goal_for_issue(issue: dict[str, Any]) -> str:
    issue_type = str(issue.get("issue_type", "") or "")
    if issue_type == "merge_content" and _issue_uses_paragraph_merge(issue):
        return (
            "Combine adjacent paragraphs into one readable paragraph while preserving every substantive requirement, "
            "regulatory statement, and action. Do not summarize."
        )
    return _optimization_goal_for_issue_type(issue_type)


def _optimization_goal_for_issue_type(issue_type: str) -> str:
    goals = {
        "semantic_redundancy": "Reduce repeated meaning and keep one authoritative statement.",
        "low_information_density": "Increase information density and reduce low-value wording.",
        "verbosity_wordiness": "Reduce word count while preserving all required facts and actions.",
        "structural_misfit": "Improve scanability by converting prose into a better structure while also reducing total size versus the source evidence.",
        "section_level_duplication": "Consolidate overlapping sections and remove repeated explanation.",
        "merge_content": (
            f"Reduce short-point stacking by converting related fragments into one compact point with at least "
            f"{MERGE_CONTENT_TARGET_WORD_REDUCTION_PERCENT}% word reduction and fewer lines."
        ),
        "over_explanation": "Reduce overlong explanation for simple concepts.",
        "irrelevant_content": "Increase document focus by removing low-alignment content.",
        "repeated_definitions": "Reduce repeated term definitions and keep one authoritative definition.",
        "flow_breaks": "Improve logical sequencing and reduce repetition caused by topic jumps.",
        "passive_voice_overuse": "Shorten indirect wording and make ownership explicit.",
        "sequential_images_layout": "Reduce vertical space by keeping related images side by side when readability is preserved.",
        "formatting_inefficiency": "Reduce avoidable whitespace and keep the same content in a more compact layout.",
    }
    return goals.get(issue_type, "Improve clarity and reduce document waste.")


def _compression_target_instruction(source_word_count: int, issue: dict[str, Any] | str = "") -> str:
    if isinstance(issue, dict):
        issue_type = str(issue.get("issue_type", "") or "")
        if issue_type == "merge_content" and _issue_uses_paragraph_merge(issue):
            return (
                "For paragraph-level merge_content, final_solution must contain at least 85% of the meaningful terms "
                "from the combined source paragraphs. Do NOT reduce word count by summarizing. "
                "Length may be similar to the combined source; only remove exact duplicate wording."
            )
    else:
        issue_type = str(issue or "")

    if issue_type == "merge_content":
        return (
            f"For merge_content, final_solution must be one line or sentence, reduce lines versus the source, "
            f"and achieve at least {MERGE_CONTENT_TARGET_WORD_REDUCTION_PERCENT}% word reduction while preserving every required action and object."
        )
    if issue_type == "verbosity_wordiness":
        if source_word_count >= HUGE_PARAGRAPH_WORD_THRESHOLD:
            return (
                f"For verbosity_wordiness, target about {HUGE_PARAGRAPH_TARGET_REDUCTION_PERCENT}% word reduction if compliance meaning can still be preserved."
            )
        return "For verbosity_wordiness, target at least 40% word reduction while preserving required facts, identifiers, values, and actions."
    if source_word_count >= HUGE_PARAGRAPH_WORD_THRESHOLD:
        return (
            f"For this very large passage, target about {HUGE_PARAGRAPH_TARGET_REDUCTION_PERCENT}% word reduction if the compliance meaning, identifiers, and section purpose can still be preserved."
        )
    return "Keep the result shorter than the source whenever possible. If that is not safe, keep it at least no longer than the source."


def _chat_completions_endpoint(api_base_url: str) -> str:
    raw = api_base_url.strip()
    if not raw:
        return raw

    parsed = urlparse(raw)
    path = parsed.path.rstrip("/")
    query = dict(parse_qsl(parsed.query, keep_blank_values=True))

    if path.endswith("/chat/completions"):
        endpoint = raw
    elif "/openai/deployments/" in path:
        path = f"{path}/chat/completions"
        if "api-version" not in query:
            query["api-version"] = "2024-02-01"
        endpoint = urlunparse(parsed._replace(path=path, query=urlencode(query)))
    elif path.endswith("/v1"):
        endpoint = urlunparse(parsed._replace(path=f"{path}/chat/completions"))
    else:
        endpoint = urlunparse(parsed._replace(path=f"{path}/chat/completions"))

    return endpoint


def _request_headers(endpoint: str, api_key: str) -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if _is_azure_openai_endpoint(endpoint):
        headers["api-key"] = api_key
    else:
        headers["Authorization"] = f"Bearer {api_key}"
    return headers


def _is_azure_openai_endpoint(endpoint: str) -> bool:
    parsed = urlparse(endpoint)
    host = (parsed.netloc or "").lower()
    path = (parsed.path or "").lower()
    return host.endswith(".openai.azure.com") or "/openai/deployments/" in path


def _extract_message_content(payload: dict[str, Any]) -> str:
    choices = payload.get("choices") or []
    if not choices:
        raise LLMReviewError("LLM response did not include choices.")
    message = choices[0].get("message") or {}
    content = message.get("content")
    if isinstance(content, str) and content.strip():
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text", "")))
            elif isinstance(item, str):
                parts.append(item)
        joined = "\n".join(part for part in parts if str(part).strip())
        if joined.strip():
            return joined
    # Some gateways put the answer in refusal / parsed fields.
    refusal = message.get("refusal")
    if isinstance(refusal, str) and refusal.strip():
        raise LLMReviewError(f"LLM refused the request: {_truncate(refusal)}")
    raise LLMReviewError("LLM response did not contain text content.")


def _parse_json_response(content: str, issue: dict[str, Any]) -> dict[str, Any]:
    cleaned = content.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`")
        cleaned = cleaned.replace("json", "", 1).strip()
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        parsed = _parse_labeled_fallback_response(cleaned)
        if parsed is None:
            raise LLMReviewError(f"LLM response was not valid JSON: {_truncate(cleaned)}") from exc

    final_solution = _coerce_llm_text_field(parsed.get("final_solution", parsed.get("rewritten_text", "")))
    raw_score = _normalize_optimization_score(parsed.get("optimization_percentage", parsed.get("optimization_score", parsed.get("optimization_gain", ""))))
    reason = str(parsed.get("reason", "")).strip()
    final_solution = _normalize_semantic_final_solution(issue, final_solution, reason)
    final_solution = _normalize_merge_content_final_solution(issue, final_solution)
    adjusted_score = _adjust_reported_optimization_score(issue, final_solution, raw_score)
    metrics_payload = _build_issue_metrics(issue, final_solution, adjusted_score, reason)

    return {
        "final_solution": final_solution,
        "optimization_percentage": _format_optimization_percentage(adjusted_score),
        "issue_optimization_score": adjusted_score,
        "reason": reason,
        "issue_type": str(parsed.get("issue_type", "")).strip(),
        "issue_metrics": metrics_payload["issue_metrics"],
        "metric_cards": metrics_payload["metric_cards"],
    }


def _coerce_llm_text_field(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        return "\n".join(_coerce_llm_text_field(item) for item in value if _coerce_llm_text_field(item)).strip()
    if isinstance(value, dict):
        for key in ("text", "content", "value", "final_solution", "rewritten_text"):
            if value.get(key):
                return _coerce_llm_text_field(value.get(key))
        return json.dumps(value, ensure_ascii=False).strip()
    return str(value or "").strip()


def _output_format_instructions(issue_type: str) -> str:
    return (
        "Output Format:\n"
        "Return valid JSON only.\n"
        "{\n"
        '  "final_solution": "<optimized content only>",\n'
        '  "optimization_percentage": 0,\n'
        '  "reason": "<semantic redundancy only; otherwise empty>"\n'
        "}"
    )


def _parse_labeled_fallback_response(content: str) -> dict[str, Any] | None:
    text = str(content or "").strip()
    if not text:
        return None

    label_map = {
        "final solution": "final_solution",
        "optimized text": "final_solution",
        "suggested solution": "rewritten_text",
        "rewritten text": "rewritten_text",
        "optimization percentage": "optimization_percentage",
        "optimization score": "optimization_score",
        "optimization gain": "optimization_score",
        "reason": "reason",
    }

    result: dict[str, Any] = {
        "final_solution": "",
        "rewritten_text": "",
        "optimization_percentage": "",
        "optimization_score": "",
        "reason": "",
    }

    current_key = None
    buffer: list[str] = []

    def flush() -> None:
        nonlocal buffer, current_key
        if current_key and buffer:
            value = " ".join(part.strip() for part in buffer if part.strip()).strip()
            if value:
                result[current_key] = value
        buffer = []

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            if current_key:
                buffer.append("")
            continue
        matched_key = None
        matched_value = ""
        for label, mapped_key in label_map.items():
            prefix = f"{label}:"
            if line.lower().startswith(prefix):
                matched_key = mapped_key
                matched_value = line[len(prefix):].strip()
                break
        if matched_key:
            flush()
            current_key = matched_key
            if matched_value:
                buffer.append(matched_value)
        elif current_key:
            buffer.append(line)

    flush()

    if not any(result.get(key) for key in ("final_solution", "rewritten_text", "optimization_percentage", "optimization_score")):
        return None
    return result


def _normalize_optimization_score(value: Any) -> int:
    if isinstance(value, (int, float)):
        return max(0, min(100, int(round(float(value)))))
    text = str(value or "").strip()
    if not text:
        return 0
    match = __import__("re").search(r"-?\d+(?:\.\d+)?", text)
    if not match:
        return 0
    return max(0, min(100, int(round(float(match.group(0))))))


def _format_optimization_percentage(score: int) -> str:
    return f"{score}%"


def _adjust_reported_optimization_score(issue: dict[str, Any], final_solution: str, raw_score: int) -> int:
    issue_type = str(issue.get("issue_type", "") or "")
    original_text = str(issue.get("original_text", "") or "")
    original_words = _word_count(original_text)
    solution_words = _word_count(final_solution)

    if issue_type == "verbosity_wordiness":
        adjusted = int(raw_score)
        if solution_words > original_words:
            adjusted = min(adjusted, 20)
        elif solution_words == original_words:
            adjusted = min(adjusted, 35)
        else:
            word_reduction = _reduction_percent(original_words, solution_words)
            if word_reduction < 40:
                adjusted = min(adjusted, 55)
        return max(0, min(100, adjusted))

    if issue_type == "merge_content":
        if isinstance(issue, dict) and _issue_uses_paragraph_merge(issue):
            adjusted = int(raw_score)
            from rewrite_engine.merge_paragraphs import content_preservation_ratio

            ratio = content_preservation_ratio(original_text, final_solution)
            if ratio < 0.85:
                adjusted = min(adjusted, 40)
            elif solution_words < int(original_words * 0.7):
                adjusted = min(adjusted, 45)
            return max(0, min(100, adjusted))

        adjusted = int(raw_score)
        word_reduction = _reduction_percent(original_words, solution_words)
        original_lines = _line_count(original_text)
        solution_lines = _line_count(final_solution)
        if solution_lines >= original_lines:
            adjusted = min(adjusted, 30)
        if word_reduction < MERGE_CONTENT_TARGET_WORD_REDUCTION_PERCENT:
            adjusted = min(adjusted, 50)
        return max(0, min(100, adjusted))

    if issue_type != "structural_misfit":
        return raw_score

    original_lines = _line_count(original_text)
    solution_lines = _line_count(final_solution)

    adjusted = int(raw_score)
    if solution_words > original_words or solution_lines > original_lines:
        adjusted = min(adjusted, 25)
    elif solution_words == original_words or solution_lines == original_lines:
        adjusted = min(adjusted, 40)

    if _structure_conversion_score(final_solution) < 50:
        adjusted = min(adjusted, 35)

    return max(0, min(100, adjusted))


def _normalize_semantic_final_solution(issue: dict[str, Any], final_solution: str, reason: str) -> str:
    issue_type = str(issue.get("issue_type", "") or "")
    if issue_type != "semantic_redundancy":
        return final_solution

    if not _semantic_should_stay_separate(issue, reason):
        return final_solution

    text = str(final_solution or "").strip()
    if not text:
        return text

    if "Sentence A Rewrite:" in text and "Sentence B Rewrite:" in text:
        return text

    normalized_lines = [line.strip() for line in text.splitlines() if line.strip()]
    if len(normalized_lines) >= 2:
        first = normalized_lines[0]
        second = " ".join(normalized_lines[1:]).strip()
        return f"Sentence A Rewrite: {first}\nSentence B Rewrite: {second}"

    parts = [part.strip() for part in re.split(r"\n\s*\n", text) if part.strip()]
    if len(parts) >= 2:
        return f"Sentence A Rewrite: {parts[0]}\nSentence B Rewrite: {' '.join(parts[1:]).strip()}"

    return f"Sentence A Rewrite: {text}\nSentence B Rewrite: [Rewrite missing from LLM response]"


def _normalize_merge_content_final_solution(issue: dict[str, Any], final_solution: str) -> str:
    if str(issue.get("issue_type", "") or "") != "merge_content":
        return final_solution

    from rewrite_engine.merge_paragraphs import ensure_paragraph_merge_text, is_paragraph_level_merge_issue

    source_text = str(issue.get("original_text", "") or "")
    source_lines = _merge_content_fragments_from_solution(source_text)
    paragraph_texts = list(source_lines)
    if not is_paragraph_level_merge_issue(issue, paragraph_texts):
        alt_paragraphs = [part.strip() for part in re.split(r"\n{2,}", source_text) if part.strip()]
        if is_paragraph_level_merge_issue(issue, alt_paragraphs):
            paragraph_texts = alt_paragraphs

    if is_paragraph_level_merge_issue(issue, paragraph_texts):
        return ensure_paragraph_merge_text(
            paragraph_texts,
            final_solution,
            optimization_type="merge_content_paragraphs",
        )

    text = str(final_solution or "").strip()
    if not text:
        return _merge_content_lines_to_single_point(source_lines) if len(source_lines) > 1 else text

    lines = _merge_content_fragments_from_solution(text)
    if len(source_lines) > 1 and _merge_content_output_is_not_single_complete_point(text, source_lines):
        return _merge_content_lines_to_single_point(source_lines)

    if len(lines) <= 1:
        normalized_text = re.sub(r"\s+", " ", lines[0] if lines else text).strip()
        if len(source_lines) > 1 and _merge_solution_drops_source_points(normalized_text, source_lines):
            return _merge_content_lines_to_single_point(source_lines)
        return normalized_text

    return _merge_content_lines_to_single_point(lines)


def _merge_content_output_is_not_single_complete_point(text: str, source_lines: list[str]) -> bool:
    normalized = str(text or "").strip()
    if not normalized:
        return True
    if _merge_solution_drops_source_points(normalized, source_lines):
        return True
    if len(_merge_content_fragments_from_solution(normalized)) > 1:
        return True
    if re.search(r"(?:^|\s)(?:first|second|third|fourth|fifth|next|finally)\s*[,:\-]", normalized, flags=re.IGNORECASE):
        return True
    return False


def _merge_content_lines_to_single_point(lines: list[str]) -> str:
    fragments: list[str] = []
    retained_number = ""
    for line in lines:
        stripped = _strip_merge_content_list_marker(line)
        number_match = re.match(r"^(\d+(?:\.\d+)+)\s+(.+)$", stripped)
        if number_match:
            if not retained_number:
                retained_number = number_match.group(1)
            stripped = number_match.group(2).strip()
        stripped = stripped.strip(" ;,")
        if stripped:
            fragments.append(stripped)

    if not fragments:
        return ""

    merged = _join_merge_content_fragments(fragments)
    if retained_number:
        merged = f"{retained_number} {merged}"
    return re.sub(r"\s+", " ", merged).strip()


def _merge_solution_drops_source_points(solution: str, source_lines: list[str]) -> bool:
    solution_tokens = set(_meaningful_merge_tokens(solution))
    if not solution_tokens:
        return True

    covered = 0
    for source_line in source_lines:
        source_tokens = set(_meaningful_merge_tokens(_strip_merge_content_list_marker(source_line)))
        if not source_tokens:
            continue
        overlap = len(source_tokens & solution_tokens)
        if overlap >= max(1, min(2, len(source_tokens))):
            covered += 1
    return covered < len([line for line in source_lines if str(line or "").strip()])


def _meaningful_merge_tokens(text: str) -> list[str]:
    stopwords = {
        "a", "an", "and", "as", "be", "by", "for", "in", "into", "is", "it", "of", "on", "or",
        "shall", "the", "then", "to", "with",
    }
    return [
        token.lower()
        for token in re.findall(r"[A-Za-z0-9']+", str(text or ""))
        if len(token) > 2 and token.lower() not in stopwords
    ]


def _strip_merge_content_list_marker(text: str) -> str:
    stripped = str(text or "").strip()
    stripped = re.sub(r"^Sentence\s+[A-Z]\s+Rewrite\s*:\s*", "", stripped, flags=re.IGNORECASE)
    stripped = re.sub(r"^(?:step|point)\s+\d+\s*[:.)-]\s+", "", stripped, flags=re.IGNORECASE)
    stripped = re.sub(r"^(?:[-*•]+|\(?[A-Za-z0-9]+\)|[A-Za-z0-9]+[.)])\s+", "", stripped)
    return stripped.strip()


def _merge_content_fragments_from_solution(text: str) -> list[str]:
    lines = [line.strip() for line in str(text or "").splitlines() if line.strip()]
    if len(lines) > 1:
        return lines

    single_line = lines[0] if lines else str(text or "").strip()
    if not single_line:
        return []

    procedure_parts = _split_inline_procedure_points(single_line)
    if len(procedure_parts) > 1:
        return procedure_parts

    numbered_parts = _split_inline_numbered_points(single_line)
    if len(numbered_parts) > 1:
        return numbered_parts

    step_parts = _split_inline_step_points(single_line)
    if len(step_parts) > 1:
        return step_parts

    sentence_label_parts = _split_inline_sentence_rewrite_points(single_line)
    if len(sentence_label_parts) > 1:
        return sentence_label_parts

    ordinal_parts = _split_inline_ordinal_points(single_line)
    if len(ordinal_parts) > 1:
        return ordinal_parts

    return [single_line]


def _split_inline_procedure_points(text: str) -> list[str]:
    matches = list(re.finditer(r"\b\d+(?:\.\d+)+\s+", str(text or "")))
    if len(matches) <= 1:
        return [str(text or "").strip()]

    parts: list[str] = []
    for index, match in enumerate(matches):
        start = match.start()
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        part = text[start:end].strip()
        if part:
            parts.append(part)
    return parts or [str(text or "").strip()]


def _split_inline_numbered_points(text: str) -> list[str]:
    matches = list(re.finditer(r"(?:^|\s)(?:\d+[\.)]|[A-Za-z][\.)])\s+", str(text or "")))
    if len(matches) <= 1:
        return [str(text or "").strip()]

    parts: list[str] = []
    for index, match in enumerate(matches):
        start = match.start()
        if text[start:start + 1].isspace():
            start += 1
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        part = text[start:end].strip()
        if part:
            parts.append(part)
    return parts or [str(text or "").strip()]


def _split_inline_step_points(text: str) -> list[str]:
    matches = list(re.finditer(r"(?:^|\s)(?:step|point)\s+\d+\s*[:.)-]\s+", str(text or ""), flags=re.IGNORECASE))
    if len(matches) <= 1:
        return [str(text or "").strip()]

    parts: list[str] = []
    for index, match in enumerate(matches):
        start = match.start()
        if text[start:start + 1].isspace():
            start += 1
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        part = text[start:end].strip()
        if part:
            parts.append(part)
    return parts or [str(text or "").strip()]


def _split_inline_sentence_rewrite_points(text: str) -> list[str]:
    matches = list(re.finditer(r"(?:^|\s)Sentence\s+[A-Z]\s+Rewrite\s*:\s*", str(text or ""), flags=re.IGNORECASE))
    if len(matches) <= 1:
        return [str(text or "").strip()]

    parts: list[str] = []
    for index, match in enumerate(matches):
        start = match.start()
        if text[start:start + 1].isspace():
            start += 1
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        part = text[start:end].strip()
        if part:
            parts.append(part)
    return parts or [str(text or "").strip()]


def _split_inline_ordinal_points(text: str) -> list[str]:
    matches = list(
        re.finditer(
            r"(?:^|\s)(?:first|second|third|fourth|fifth|next|finally)\s*[,:\-]\s+",
            str(text or ""),
            flags=re.IGNORECASE,
        )
    )
    if len(matches) <= 1:
        return [str(text or "").strip()]

    parts: list[str] = []
    for index, match in enumerate(matches):
        start = match.start()
        if text[start:start + 1].isspace():
            start += 1
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        part = text[start:end].strip()
        if part:
            parts.append(part)
    return parts or [str(text or "").strip()]


def _join_merge_content_fragments(fragments: list[str]) -> str:
    cleaned = [fragment.rstrip(".;") for fragment in fragments if fragment.strip()]
    if not cleaned:
        return ""
    if len(cleaned) == 1:
        return cleaned[0].strip() + "."

    continuation = [_lowercase_initial_for_continuation(fragment) for fragment in cleaned[1:]]
    if len(cleaned) == 2:
        return f"{cleaned[0]}, and {continuation[0]}.".strip()

    joined = "; ".join([cleaned[0], *continuation[:-1]])
    if joined:
        joined = f"{joined}; and {continuation[-1]}"
    else:
        joined = continuation[-1]
    return joined.strip() + "."


def _lowercase_initial_for_continuation(text: str) -> str:
    stripped = str(text or "").strip()
    if len(stripped) < 2 or not stripped[0].isupper() or not stripped[1].islower():
        return stripped
    return stripped[0].lower() + stripped[1:]


def _semantic_metric_source_text(issue: dict[str, Any]) -> str:
    original_text = str(issue.get("original_text", "") or "").strip()
    duplicate_text = str((issue.get("duplicate_of") or {}).get("text", "") or "").strip()
    if duplicate_text:
        return f"{original_text}\n{duplicate_text}".strip()
    return original_text


def _semantic_metric_solution_text(final_solution: str) -> str:
    lines = []
    for raw_line in str(final_solution or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        line = re.sub(r"^Sentence\s+[AB]\s+Rewrite:\s*", "", line, flags=re.IGNORECASE)
        lines.append(line)
    return "\n".join(lines).strip()


WORD_RE = re.compile(r"\b[\w'-]+\b")
FILLER_PHRASES = (
    "it is important to note",
    "for the purpose of",
    "in order to",
    "due to the fact that",
    "at this point in time",
    "it should be noted that",
    "really",
    "very",
)
PASSIVE_RE = re.compile(
    r"\b(am|are|is|was|were|be|been|being|shall be|will be|should be|must be)\s+"
    r"(?:\w+ly\s+)?(\w+(?:ed|en)|built|done|made|given|known|shown|seen|kept|sent|set|put|held|written|ensured)\b",
    re.IGNORECASE,
)


def _build_issue_metrics(issue: dict[str, Any], final_solution: str, score: int, reason: str) -> dict[str, Any]:
    issue_type = str(issue.get("issue_type", "") or "")
    original_text = str(issue.get("original_text", "") or "")
    metric_original_text = original_text
    metric_solution_text = final_solution
    if issue_type == "semantic_redundancy":
        metric_original_text = _semantic_metric_source_text(issue)
        metric_solution_text = _semantic_metric_solution_text(final_solution)

    original_words = _word_count(metric_original_text)
    solution_words = _word_count(metric_solution_text)
    original_chars = len(original_text.strip())
    solution_chars = len(final_solution.strip())
    word_reduction_percent = _reduction_percent(original_words, solution_words)
    char_reduction_percent = _reduction_percent(original_chars, solution_chars)
    base_metrics: dict[str, Any] = {
        "issue_optimization_score": score,
        "original_words": original_words,
        "solution_words": solution_words,
        "word_reduction_percent": word_reduction_percent,
        "character_reduction_percent": char_reduction_percent,
    }

    if issue_type == "semantic_redundancy":
        similarity_percentage = round(float(issue.get("similarity", 0.0) or 0.0) * 100, 1)
        merged = _semantic_merge_applied(issue, final_solution, reason)
        duplicate_items_before = 2 if issue.get("duplicate_of") else 1
        duplicate_items_after = 1 if merged and duplicate_items_before > 1 else duplicate_items_before
        original_lines = _line_count(metric_original_text)
        solution_lines = _line_count(metric_solution_text)
        line_reduction_percent = _reduction_percent(original_lines, solution_lines)
        base_metrics.update(
            {
                "similarity_percent": similarity_percentage,
                "duplicate_items_before": duplicate_items_before,
                "duplicate_items_after": duplicate_items_after,
                "original_lines": original_lines,
                "solution_lines": solution_lines,
                "line_reduction_percent": line_reduction_percent,
            }
        )
        cards = [
            _metric_card("Optimization Score", f"{score}/100"),
            _metric_card("Word Reduction", f"{word_reduction_percent}%"),
        ]
        return {"issue_metrics": base_metrics, "metric_cards": cards}

    if issue_type == "low_information_density":
        filler_removed = max(0, _filler_count(original_text) - _filler_count(final_solution))
        token_diversity_improvement = _token_diversity_delta(original_text, final_solution)
        base_metrics.update(
            {
                "filler_phrases_removed": filler_removed,
                "token_diversity_improvement_percent": token_diversity_improvement,
            }
        )
        cards = [
            _metric_card("Optimization Score", f"{score}/100"),
            _metric_card("Word Reduction", f"{word_reduction_percent}%"),
            _metric_card("Filler Removed", str(filler_removed)),
            _metric_card("Token Diversity", f"{token_diversity_improvement}%"),
        ]
        return {"issue_metrics": base_metrics, "metric_cards": cards}

    if issue_type == "verbosity_wordiness":
        filler_removed = max(0, _filler_count(original_text) - _filler_count(final_solution))
        sentence_length_reduction = _sentence_length_reduction_percent(original_text, final_solution)
        base_metrics.update(
            {
                "filler_phrases_removed": filler_removed,
                "sentence_length_reduction_percent": sentence_length_reduction,
            }
        )
        cards = [
            _metric_card("Optimization Score", f"{score}/100"),
            _metric_card("Word Reduction", f"{word_reduction_percent}%"),
            _metric_card("Sentence Length", f"{sentence_length_reduction}%"),
            _metric_card("Filler Removed", str(filler_removed)),
        ]
        return {"issue_metrics": base_metrics, "metric_cards": cards}

    if issue_type == "structural_misfit":
        original_lines = _line_count(original_text)
        solution_lines = _line_count(final_solution)
        line_reduction_percent = _reduction_percent(original_lines, solution_lines)
        structure_conversion_score = _structure_conversion_score(final_solution)
        readability_improvement_percent = _readability_improvement_percent(original_text, final_solution)
        base_metrics.update(
            {
                "original_lines": original_lines,
                "solution_lines": solution_lines,
                "line_reduction_percent": line_reduction_percent,
                "structure_conversion_score": structure_conversion_score,
                "readability_improvement_percent": readability_improvement_percent,
            }
        )
        cards = [
            _metric_card("Optimization Score", f"{score}/100"),
            _metric_card("Line Reduction", f"{line_reduction_percent}%"),
            _metric_card("Structure Score", f"{structure_conversion_score}%"),
            _metric_card("Readability", f"{readability_improvement_percent}%"),
        ]
        return {"issue_metrics": base_metrics, "metric_cards": cards}

    if issue_type == "section_level_duplication":
        similarity_percentage = round(float(issue.get("similarity", 0.0) or 0.0) * 100, 1)
        sections_before = 2 if issue.get("duplicate_of") else 1
        sections_after = 1 if _semantic_merge_applied(issue, final_solution, reason) and sections_before > 1 else sections_before
        duplicated_lines_reduced = max(0, _line_count(original_text) - _line_count(final_solution))
        base_metrics.update(
            {
                "section_similarity_percent": similarity_percentage,
                "sections_before": sections_before,
                "sections_after": sections_after,
                "section_word_reduction_percent": word_reduction_percent,
                "duplicated_lines_reduced": duplicated_lines_reduced,
            }
        )
        cards = [
            _metric_card("Optimization Score", f"{score}/100"),
            _metric_card("Section Similarity", f"{similarity_percentage}%"),
            _metric_card("Word Reduction", f"{word_reduction_percent}%"),
            _metric_card("Lines Reduced", str(duplicated_lines_reduced)),
        ]
        return {"issue_metrics": base_metrics, "metric_cards": cards}

    if issue_type == "merge_content":
        original_lines = _line_count(original_text)
        solution_lines = _line_count(final_solution)
        line_reduction_percent = _reduction_percent(original_lines, solution_lines)
        meets_word_reduction_target = word_reduction_percent >= MERGE_CONTENT_TARGET_WORD_REDUCTION_PERCENT
        reduces_lines = solution_lines < original_lines
        base_metrics.update(
            {
                "original_lines": original_lines,
                "solution_lines": solution_lines,
                "line_reduction_percent": line_reduction_percent,
                "target_word_reduction_percent": MERGE_CONTENT_TARGET_WORD_REDUCTION_PERCENT,
                "meets_word_reduction_target": meets_word_reduction_target,
                "reduces_lines": reduces_lines,
            }
        )
        cards = [
            _metric_card("Optimization Score", f"{score}/100"),
            _metric_card("Word Reduction", f"{word_reduction_percent}%"),
            _metric_card("Target Reduction", f"{MERGE_CONTENT_TARGET_WORD_REDUCTION_PERCENT}%+"),
            _metric_card("Line Reduction", f"{line_reduction_percent}%"),
        ]
        return {"issue_metrics": base_metrics, "metric_cards": cards}

    if issue_type == "over_explanation":
        sentence_reduction_percent = _reduction_percent(_sentence_count(original_text), _sentence_count(final_solution))
        base_metrics.update(
            {
                "compression_percent": word_reduction_percent,
                "sentence_reduction_percent": sentence_reduction_percent,
            }
        )
        cards = [
            _metric_card("Optimization Score", f"{score}/100"),
            _metric_card("Compression", f"{word_reduction_percent}%"),
            _metric_card("Sentence Reduction", f"{sentence_reduction_percent}%"),
        ]
        return {"issue_metrics": base_metrics, "metric_cards": cards}

    if issue_type == "irrelevant_content":
        removed_words = max(0, original_words - solution_words)
        removed_characters = max(0, original_chars - solution_chars)
        retained_content_percent = round((solution_words / original_words) * 100) if original_words else 0
        relevance_improvement_percent = min(100, max(score, word_reduction_percent))
        base_metrics.update(
            {
                "removed_words": removed_words,
                "removed_characters": removed_characters,
                "relevance_improvement_percent": relevance_improvement_percent,
                "retained_content_percent": retained_content_percent,
            }
        )
        cards = [
            _metric_card("Optimization Score", f"{score}/100"),
            _metric_card("Removed Words", str(removed_words)),
            _metric_card("Relevance Gain", f"{relevance_improvement_percent}%"),
            _metric_card("Retained Content", f"{retained_content_percent}%"),
        ]
        return {"issue_metrics": base_metrics, "metric_cards": cards}

    if issue_type == "repeated_definitions":
        definitions_before = 2 if issue.get("duplicate_of") else 1
        definitions_after = 1 if _semantic_merge_applied(issue, final_solution, reason) and definitions_before > 1 else definitions_before
        duplicate_definitions_removed = max(0, definitions_before - definitions_after)
        cross_reference_count = _cross_reference_count(final_solution)
        base_metrics.update(
            {
                "definitions_before": definitions_before,
                "definitions_after": definitions_after,
                "duplicate_definitions_removed": duplicate_definitions_removed,
                "cross_reference_count": cross_reference_count,
            }
        )
        cards = [
            _metric_card("Optimization Score", f"{score}/100"),
            _metric_card("Word Reduction", f"{word_reduction_percent}%"),
            _metric_card("Definitions After", str(definitions_after)),
            _metric_card("Cross References", str(cross_reference_count)),
        ]
        return {"issue_metrics": base_metrics, "metric_cards": cards}

    if issue_type == "flow_breaks":
        paragraphs_reordered = 1 if final_solution.strip() and final_solution.strip() != original_text.strip() else 0
        sequence_improvement_percent = min(100, max(score, 40 if paragraphs_reordered else 0))
        topic_continuity_improvement_percent = min(100, max(word_reduction_percent, 35 if paragraphs_reordered else 0))
        base_metrics.update(
            {
                "paragraphs_reordered": paragraphs_reordered,
                "sequence_improvement_percent": sequence_improvement_percent,
                "topic_continuity_improvement_percent": topic_continuity_improvement_percent,
            }
        )
        cards = [
            _metric_card("Optimization Score", f"{score}/100"),
            _metric_card("Paragraphs Reordered", str(paragraphs_reordered)),
            _metric_card("Sequence Gain", f"{sequence_improvement_percent}%"),
            _metric_card("Topic Continuity", f"{topic_continuity_improvement_percent}%"),
        ]
        return {"issue_metrics": base_metrics, "metric_cards": cards}

    if issue_type == "passive_voice_overuse":
        passive_before = _passive_count(original_text)
        passive_after = _passive_count(final_solution)
        active_conversion_count = max(0, passive_before - passive_after)
        passive_reduction_percent = _reduction_percent(passive_before, passive_after)
        base_metrics.update(
            {
                "passive_count_before": passive_before,
                "passive_count_after": passive_after,
                "passive_reduction_percent": passive_reduction_percent,
                "active_conversion_count": active_conversion_count,
            }
        )
        cards = [
            _metric_card("Optimization Score", f"{score}/100"),
            _metric_card("Word Reduction", f"{word_reduction_percent}%"),
            _metric_card("Passive Removed", str(active_conversion_count)),
            _metric_card("Passive Reduction", f"{passive_reduction_percent}%"),
        ]
        return {"issue_metrics": base_metrics, "metric_cards": cards}

    if issue_type == "formatting_inefficiency":
        original_lines = _line_count(original_text)
        solution_lines = _line_count(final_solution)
        line_reduction_percent = _reduction_percent(original_lines, solution_lines)
        blank_line_compaction_percent = min(100, max(score, line_reduction_percent))
        base_metrics.update(
            {
                "original_lines": original_lines,
                "solution_lines": solution_lines,
                "line_reduction_percent": line_reduction_percent,
                "blank_line_compaction_percent": blank_line_compaction_percent,
            }
        )
        cards = [
            _metric_card("Optimization Score", f"{score}/100"),
            _metric_card("Line Reduction", f"{line_reduction_percent}%"),
            _metric_card("Whitespace Gain", f"{blank_line_compaction_percent}%"),
        ]
        return {"issue_metrics": base_metrics, "metric_cards": cards}

    cards = [
        _metric_card("Optimization Score", f"{score}/100"),
        _metric_card("Word Reduction", f"{word_reduction_percent}%"),
    ]
    return {"issue_metrics": base_metrics, "metric_cards": cards}


def _metric_card(label: str, value: str) -> dict[str, str]:
    return {"label": label, "value": value}


def _word_count(text: str) -> int:
    return len(WORD_RE.findall(text or ""))


def _line_count(text: str) -> int:
    lines = [line.strip() for line in str(text or "").splitlines() if line.strip()]
    return len(lines) if lines else (1 if str(text or "").strip() else 0)


def _sentence_count(text: str) -> int:
    parts = [part.strip() for part in re.split(r"[.!?]+", str(text or "")) if part.strip()]
    return len(parts)


def _reduction_percent(before: int, after: int) -> int:
    if before <= 0:
        return 0
    return max(0, min(100, int(round(((before - after) / before) * 100))))


def _filler_count(text: str) -> int:
    normalized = str(text or "").lower()
    return sum(normalized.count(phrase) for phrase in FILLER_PHRASES)


def _unique_token_ratio(text: str) -> float:
    tokens = [token.lower() for token in WORD_RE.findall(text or "")]
    if not tokens:
        return 0.0
    return len(set(tokens)) / len(tokens)


def _token_diversity_delta(original_text: str, final_solution: str) -> int:
    original_ratio = _unique_token_ratio(original_text)
    solution_ratio = _unique_token_ratio(final_solution)
    return max(0, min(100, int(round((solution_ratio - original_ratio) * 100))))


def _sentence_length_reduction_percent(original_text: str, final_solution: str) -> int:
    original_sentence_count = max(1, _sentence_count(original_text))
    solution_sentence_count = max(1, _sentence_count(final_solution))
    original_avg = _word_count(original_text) / original_sentence_count
    solution_avg = _word_count(final_solution) / solution_sentence_count
    if original_avg <= 0:
        return 0
    return max(0, min(100, int(round(((original_avg - solution_avg) / original_avg) * 100))))


def _structure_conversion_score(text: str) -> int:
    stripped = str(text or "").strip()
    if not stripped:
        return 0
    if any(marker in stripped for marker in ("\n-", "\n*", "|", "\n1.")):
        return 100
    if ":" in stripped or ";" in stripped:
        return 75
    return 50


def _readability_improvement_percent(original_text: str, final_solution: str) -> int:
    original_avg = _avg_words_per_line(original_text)
    solution_avg = _avg_words_per_line(final_solution)
    if original_avg <= 0:
        return 0
    return max(0, min(100, int(round(((original_avg - solution_avg) / original_avg) * 100))))


def _avg_words_per_line(text: str) -> float:
    lines = [line.strip() for line in str(text or "").splitlines() if line.strip()]
    if not lines:
        return float(_word_count(text))
    return sum(_word_count(line) for line in lines) / len(lines)


def _cross_reference_count(text: str) -> int:
    normalized = str(text or "").lower()
    phrases = ("see ", "refer to", "refer back", "defined above", "see above", "cross-reference")
    return sum(normalized.count(phrase) for phrase in phrases)


def _passive_count(text: str) -> int:
    return len(PASSIVE_RE.findall(text or ""))


def _semantic_merge_applied(issue: dict[str, Any], final_solution: str, reason: str) -> bool:
    same_section_candidate = _same_section_candidate(
        issue.get("section_context") or {},
        (issue.get("duplicate_of") or {}).get("section_context") or {},
    )
    if "kept separate" in reason.lower():
        return False
    if "merged" in reason.lower():
        return True
    normalized = final_solution.strip()
    if "\n" in normalized:
        return False
    return same_section_candidate and bool(normalized)


def _semantic_should_stay_separate(issue: dict[str, Any], reason: str) -> bool:
    if str(issue.get("issue_type", "") or "") != "semantic_redundancy":
        return False
    if "kept separate" in reason.lower():
        return True
    return not _same_section_candidate(
        issue.get("section_context") or {},
        (issue.get("duplicate_of") or {}).get("section_context") or {},
    )


def _same_section_candidate(section_context: dict[str, Any], duplicate_section_context: dict[str, Any]) -> bool:
    current_section = str(section_context.get("current_section", "") or "").strip().lower()
    compared_section = str(duplicate_section_context.get("current_section", "") or "").strip().lower()
    current_path = str(section_context.get("section_path", "") or "").strip().lower()
    compared_path = str(duplicate_section_context.get("section_path", "") or "").strip().lower()
    if current_path and compared_path and current_path == compared_path:
        return True
    if current_section and compared_section and current_section == compared_section:
        return True
    return False


def _post_json(
    endpoint: str,
    headers: dict[str, str],
    payload: dict[str, Any],
    timeout_seconds: int = 60,
) -> dict[str, Any]:
    raw_body = json.dumps(payload).encode("utf-8")
    req = urllib_request.Request(endpoint, data=raw_body, headers=headers, method="POST")
    timeout = max(15, int(timeout_seconds or 60))
    try:
        with urllib_request.urlopen(req, timeout=timeout) as response:
            body = response.read().decode("utf-8")
    except urllib_error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise LLMReviewError(f"LLM request failed with status {exc.code}: {_truncate(detail)}") from exc
    except urllib_error.URLError as exc:
        raise LLMReviewError(f"LLM request failed: {exc.reason}") from exc

    try:
        return json.loads(body)
    except json.JSONDecodeError as exc:
        raise LLMReviewError(f"LLM endpoint did not return valid JSON: {_truncate(body)}") from exc


def _truncate(text: str, limit: int = 240) -> str:
    normalized = " ".join(str(text).split())
    if len(normalized) <= limit:
        return normalized
    return f"{normalized[: limit - 3]}..."
