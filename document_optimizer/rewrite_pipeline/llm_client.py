"""LLM client wrapper — classifies infrastructure vs content failures."""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger("rewrite_pipeline.llm_client")

# Module load fingerprint — proves which code the process imported.
LLM_CLIENT_BUILD_ID = "rewrite-llm-client-2026-07-11-budget-4000-8000"


class LlmInfrastructureError(RuntimeError):
    """Timeout, auth, endpoint unavailable, rate limit — only these may trigger fallback."""

    def __init__(self, message: str, *, reason_code: str) -> None:
        super().__init__(message)
        self.reason_code = reason_code


@dataclass
class LlmCallResult:
    text: str
    endpoint: str
    model: str
    latency_ms: float
    raw: dict[str, Any]


def classify_exception(exc: BaseException) -> tuple[bool, str]:
    """Return (is_infrastructure, reason_code)."""
    message = str(exc).lower()
    if any(token in message for token in ("timeout", "timed out", "deadline")):
        return True, "api_timeout"
    if any(token in message for token in ("401", "403", "unauthorized", "authentication", "api key", "access denied")):
        return True, "authentication_failure"
    if any(token in message for token in ("404", "dns", "connection", "unreachable", "refused", "name or service")):
        return True, "endpoint_unavailable"
    if any(token in message for token in ("429", "rate limit", "too many requests", "quota")):
        return True, "rate_limit_exceeded"
    if any(token in message for token in ("502", "503", "504", "bad gateway", "service unavailable")):
        return True, "endpoint_unavailable"
    return False, "llm_content_or_unknown_error"


def _usage_fields(raw: dict[str, Any]) -> dict[str, Any]:
    usage = raw.get("usage") if isinstance(raw.get("usage"), dict) else {}
    details = usage.get("completion_tokens_details") if isinstance(usage.get("completion_tokens_details"), dict) else {}
    choice = ((raw.get("choices") or [{}])[0] or {})
    return {
        "prompt_tokens": usage.get("prompt_tokens"),
        "completion_tokens": usage.get("completion_tokens"),
        "reasoning_tokens": int(details.get("reasoning_tokens") or 0),
        "finish_reason": str(choice.get("finish_reason") or ""),
        "total_tokens": usage.get("total_tokens"),
    }


async def call_llm(
    messages: list[dict[str, Any]],
    llm_config: dict[str, Any],
    *,
    max_completion_tokens: int = 4000,
    retry_token_budget: int = 8000,
    orchestrator_attempt: int = 1,
    _reasoning_budget_retry: bool = True,
) -> LlmCallResult:
    if not llm_config or not llm_config.get("api_key"):
        raise LlmInfrastructureError("LLM configuration missing api_key", reason_code="authentication_failure")
    if not llm_config.get("api_base_url"):
        raise LlmInfrastructureError("LLM configuration missing api_base_url", reason_code="endpoint_unavailable")
    if not llm_config.get("model"):
        raise LlmInfrastructureError("LLM configuration missing model/deployment", reason_code="endpoint_unavailable")

    model = str(llm_config.get("display_model") or llm_config.get("model") or "")
    deployment = str(llm_config.get("model") or "")
    budget_retry_no = 0 if _reasoning_budget_retry else 1

    logger.info(
        "rewrite_llm_request build_id=%s model=%s deployment=%s completion_token_limit=%s "
        "orchestrator_attempt=%s budget_retry=%s endpoint=%s",
        LLM_CLIENT_BUILD_ID,
        model,
        deployment,
        max_completion_tokens,
        orchestrator_attempt,
        budget_retry_no,
        str(llm_config.get("api_base_url") or "")[:120],
    )

    started = time.perf_counter()
    try:
        from llm_integration import generate_text_response

        data = await generate_text_response(
            messages=messages,
            llm_config=llm_config,
            max_completion_tokens=max_completion_tokens,
        )
    except Exception as exc:
        is_infra, code = classify_exception(exc)
        if is_infra:
            raise LlmInfrastructureError(str(exc), reason_code=code) from exc
        raise RuntimeError(str(exc)) from exc

    latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
    raw = dict(data.get("raw") or {})
    usage = _usage_fields(raw)
    text = str(data.get("text") or "").strip()

    logger.info(
        "rewrite_llm_response build_id=%s model=%s deployment=%s prompt_tokens=%s "
        "completion_token_limit=%s completion_tokens=%s reasoning_tokens=%s finish_reason=%s "
        "orchestrator_attempt=%s budget_retry=%s content_chars=%s latency_ms=%s",
        LLM_CLIENT_BUILD_ID,
        model,
        deployment,
        usage.get("prompt_tokens"),
        max_completion_tokens,
        usage.get("completion_tokens"),
        usage.get("reasoning_tokens"),
        usage.get("finish_reason"),
        orchestrator_attempt,
        budget_retry_no,
        len(text),
        latency_ms,
    )

    if not text:
        reasoning_tokens = int(usage.get("reasoning_tokens") or 0)
        finish_reason = str(usage.get("finish_reason") or "")
        logger.error(
            "rewrite_llm_empty build_id=%s model=%s deployment=%s finish_reason=%s "
            "reasoning_tokens=%s completion_tokens=%s completion_token_limit=%s "
            "orchestrator_attempt=%s budget_retry=%s",
            LLM_CLIENT_BUILD_ID,
            model,
            deployment,
            finish_reason,
            reasoning_tokens,
            usage.get("completion_tokens"),
            max_completion_tokens,
            orchestrator_attempt,
            budget_retry_no,
        )
        # Reasoning models can burn the whole budget on reasoning_tokens.
        retry_budget = max(int(retry_token_budget or 8000), 8000)
        if (
            _reasoning_budget_retry
            and finish_reason == "length"
            and reasoning_tokens > 0
            and int(max_completion_tokens) < retry_budget
        ):
            logger.warning(
                "rewrite_llm_budget_bump build_id=%s %s -> %s orchestrator_attempt=%s "
                "(reasoning exhaustion; NOT an orchestrator retry)",
                LLM_CLIENT_BUILD_ID,
                max_completion_tokens,
                retry_budget,
                orchestrator_attempt,
            )
            return await call_llm(
                messages,
                llm_config,
                max_completion_tokens=retry_budget,
                retry_token_budget=retry_budget,
                orchestrator_attempt=orchestrator_attempt,
                _reasoning_budget_retry=False,
            )
        if finish_reason == "length" and reasoning_tokens > 0:
            raise RuntimeError(
                "LLM returned empty content because the completion budget was exhausted by "
                f"reasoning_tokens={reasoning_tokens} (finish_reason=length). "
                f"Tried max_completion_tokens={max_completion_tokens}."
            )
        raise RuntimeError(
            f"LLM returned empty content (finish_reason={finish_reason or 'unknown'}, "
            f"reasoning_tokens={reasoning_tokens})."
        )

    return LlmCallResult(
        text=text,
        endpoint=str(data.get("endpoint") or ""),
        model=str(data.get("model") or llm_config.get("model") or ""),
        latency_ms=latency_ms,
        raw=raw,
    )
