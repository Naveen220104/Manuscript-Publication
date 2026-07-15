"""LLM config shim for standalone document_optimizer (env/.env fallback in main)."""
from __future__ import annotations

LLM_NOT_CONFIGURED_MESSAGE = (
    "LLM is not configured. Add AZURE_OPENAI_* or OPENAI_* keys to .env and restart."
)


class LLMConfigService:
    def is_configured(self) -> bool:
        return False

    def to_optimizer_config(self) -> dict[str, str]:
        return {}


def get_llm_config_service() -> LLMConfigService:
    return LLMConfigService()
