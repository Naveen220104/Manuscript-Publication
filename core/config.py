"""Minimal settings shim for running document_optimizer standalone."""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

_ROOT = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(_ROOT / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    llm_provider: str = "azure_openai"
    llm_api_key: str = ""
    llm_api_base_url: str = ""
    llm_deployment: str = ""
    llm_api_version: str = ""
    llm_model: str = ""
    openai_api_key: str = ""
    openai_model: str = "gpt-4o"
    azure_openai_api_key: str = ""
    azure_openai_endpoint: str = ""
    azure_openai_deployment_name: str = ""
    azure_openai_api_version: str = ""
    azure_openai_model_name: str = ""

    rewrite_require_llm: bool = Field(default=False, validation_alias="REWRITE_REQUIRE_LLM")
    rewrite_max_retries: int = 3
    rewrite_completion_token_budget: int = 4000
    rewrite_retry_token_budget: int = 8000
    rewrite_semantic_min_score: float = 0.82
    rewrite_reviewer_min_score: float = 70.0
    rewrite_self_review_enabled: bool = True
    llm_max_retries: int = 2

    development_session_mode: bool = Field(default=False, validation_alias="DEVELOPMENT_SESSION_MODE")
    local_development: bool = Field(default=False, validation_alias="LOCAL_DEVELOPMENT")
    rag_builder_enabled: bool = Field(default=False, validation_alias="RAG_BUILDER_ENABLED")


@lru_cache
def get_settings() -> Settings:
    return Settings()
