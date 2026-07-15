"""Startup and runtime LLM environment verification."""
from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any

logger = logging.getLogger("rewrite_pipeline.env_verify")

_LAST_VERIFY: dict[str, Any] = {}


def last_verification() -> dict[str, Any]:
    return dict(_LAST_VERIFY)


def _env_file_exists() -> tuple[bool, str]:
    candidates = [
        Path(__file__).resolve().parents[2] / ".env",
        Path.cwd() / ".env",
        Path(__file__).resolve().parents[3] / ".env",
    ]
    for path in candidates:
        if path.is_file():
            return True, str(path)
    return False, ""


def _read_dotenv_nonempty(keys: list[str]) -> dict[str, str]:
    """Read first non-empty values from .env then .env.local (skip blank overrides)."""
    found: dict[str, str] = {}
    roots = [
        Path(__file__).resolve().parents[2],
        Path.cwd(),
        Path(__file__).resolve().parents[3],
    ]
    files: list[Path] = []
    for root in roots:
        files.append(root / ".env")
        files.append(root / ".env.local")
    for path in files:
        if not path.is_file():
            continue
        try:
            for line in path.read_text(encoding="utf-8").splitlines():
                raw = line.strip()
                if not raw or raw.startswith("#") or "=" not in raw:
                    continue
                name, value = raw.split("=", 1)
                name = name.strip()
                value = value.strip().strip('"').strip("'")
                if name in keys and value and name not in found:
                    found[name] = value
        except Exception:
            continue
    return found


def resolve_llm_config_safe() -> dict[str, Any]:
    """Resolve optimizer LLM config without raising HTTP exceptions."""
    # Prefer the same server resolver used by rewrite routes.
    for importer in (
        lambda: __import__("main", fromlist=["_server_llm_default_config"])._server_llm_default_config,
        lambda: __import__(
            "document_optimizer.main", fromlist=["_server_llm_default_config"]
        )._server_llm_default_config,
    ):
        try:
            fn = importer()
            config = dict(fn() or {})
            if config.get("api_key"):
                return config
        except Exception:
            continue

    # Direct .env / settings fallback (works in scripts and tests).
    # Note: empty values in .env.local must not wipe real secrets from .env.
    try:
        from core.config import get_settings

        settings = get_settings()
        provider = str(settings.llm_provider or "azure_openai").strip().lower()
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
        provider = str(dotenv_vals.get("LLM_PROVIDER") or provider or "azure_openai").strip().lower()
        # Prefer nonempty dotenv (.env over blank .env.local) so Settings defaults
        # like azure_openai_deployment_name="gpt-4o" cannot mask the real deployment.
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
            return {
                "api_base_url": "https://api.openai.com/v1",
                "api_key": api_key,
                "model": model,
                "display_model": model,
            }
    except Exception as exc:
        logger.warning("Could not resolve LLM config from settings: %s", exc)
    return {}


def rewrite_settings() -> dict[str, Any]:
    try:
        from core.config import get_settings

        settings = get_settings()
        return {
            "require_llm": bool(getattr(settings, "rewrite_require_llm", True)),
            "max_retries": int(getattr(settings, "rewrite_max_retries", 3) or 3),
            "completion_token_budget": int(getattr(settings, "rewrite_completion_token_budget", 4000) or 4000),
            "retry_token_budget": int(getattr(settings, "rewrite_retry_token_budget", 8000) or 8000),
            # Explicitly NOT llm_max_retries / LLM_MAX_RETRIES (general invoker only).
            "llm_max_retries_ignored": int(getattr(settings, "llm_max_retries", 2) or 2),
            "semantic_min": float(getattr(settings, "rewrite_semantic_min_score", 0.82) or 0.82),
            "reviewer_min": float(getattr(settings, "rewrite_reviewer_min_score", 70.0) or 70.0),
            "self_review_enabled": bool(getattr(settings, "rewrite_self_review_enabled", True)),
            "provider": str(getattr(settings, "llm_provider", "") or ""),
        }
    except Exception:
        return {
            "require_llm": True,
            "max_retries": 3,
            "completion_token_budget": 4000,
            "retry_token_budget": 8000,
            "llm_max_retries_ignored": int(os.getenv("LLM_MAX_RETRIES", "2") or 2),
            "semantic_min": 0.82,
            "reviewer_min": 70.0,
            "self_review_enabled": True,
            "provider": os.getenv("LLM_PROVIDER", "azure_openai"),
        }


def active_rewrite_runtime_config() -> dict[str, Any]:
    """Startup / health snapshot of the rewrite engine configuration actually in force."""
    import inspect

    from rewrite_pipeline import llm_client as llm_client_mod
    from rewrite_pipeline import models as models_mod

    settings = rewrite_settings()
    config = resolve_llm_config_safe()
    return {
        "llm_client_build_id": getattr(llm_client_mod, "LLM_CLIENT_BUILD_ID", "unknown"),
        "llm_client_module_path": inspect.getfile(llm_client_mod),
        "models_module_path": inspect.getfile(models_mod),
        "completion_token_budget": settings.get("completion_token_budget"),
        "retry_token_budget": settings.get("retry_token_budget"),
        "max_retries": settings.get("max_retries"),
        "rewrite_max_retries_source": "REWRITE_MAX_RETRIES / settings.rewrite_max_retries",
        "llm_max_retries_not_used_by_rewrite_pipeline": settings.get("llm_max_retries_ignored"),
        "deployment": config.get("model") or "",
        "model": config.get("display_model") or config.get("model") or "",
        "endpoint": str(config.get("api_base_url") or "")[:160],
        "request_max_tokens_default": models_mod.RewriteRequest.__dataclass_fields__["max_tokens"].default,
    }


async def connectivity_probe(llm_config: dict[str, Any] | None = None) -> dict[str, Any]:
    config = dict(llm_config or resolve_llm_config_safe())
    if not config.get("api_key") or not config.get("api_base_url") or not config.get("model"):
        return {
            "ok": False,
            "reachable": False,
            "authentication": "missing",
            "reason": "LLM api_key, api_base_url, or model missing",
            "suggested_fix": "Set AZURE_OPENAI_* or OPENAI_* / LLM_* in .env and restart.",
            "config": _safe_config_view(config),
        }
    try:
        from llm_integration import generate_text_response

        result = await generate_text_response(
            messages=[
                {"role": "system", "content": "Reply with exactly: OK"},
                {"role": "user", "content": "Health check. Reply OK."},
            ],
            llm_config=config,
            max_completion_tokens=16,
        )
        text = str(result.get("text") or "").strip()
        return {
            "ok": True,
            "reachable": True,
            "authentication": "success",
            "endpoint": result.get("endpoint"),
            "model": result.get("model") or config.get("model"),
            "sample": text[:80],
            "config": _safe_config_view(config),
        }
    except Exception as exc:
        message = str(exc)
        auth_fail = any(token in message.lower() for token in ("401", "403", "unauthorized", "authentication", "api key"))
        return {
            "ok": False,
            "reachable": not auth_fail,
            "authentication": "failed" if auth_fail else "unknown",
            "reason": message,
            "suggested_fix": "Verify endpoint, deployment, api-version, and API key. Test with POST /optimizer/llm/test-config.",
            "config": _safe_config_view(config),
            "exception": message,
        }


def _safe_config_view(config: dict[str, Any]) -> dict[str, Any]:
    key = str(config.get("api_key") or "")
    return {
        "api_base_url": str(config.get("api_base_url") or ""),
        "model": str(config.get("model") or ""),
        "display_model": str(config.get("display_model") or ""),
        "api_key_present": bool(key),
        "api_key_suffix": key[-4:] if len(key) >= 4 else "",
    }


async def verify_llm_runtime(*, probe_api: bool = True) -> dict[str, Any]:
    """Phase 2 / startup verification. Stores result for health endpoint."""
    env_ok, env_path = _env_file_exists()
    settings = rewrite_settings()
    config = resolve_llm_config_safe()
    missing: list[str] = []
    if not config.get("api_key"):
        missing.append("API key (LLM_API_KEY / AZURE_OPENAI_API_KEY / OPENAI_API_KEY)")
    if not config.get("api_base_url"):
        missing.append("Endpoint (LLM_API_BASE_URL / AZURE_OPENAI_ENDPOINT)")
    if not config.get("model"):
        missing.append("Model/Deployment (LLM_DEPLOYMENT / AZURE_OPENAI_DEPLOYMENT_NAME)")
    if not settings.get("provider"):
        missing.append("Provider (LLM_PROVIDER)")

    probe: dict[str, Any] = {"ok": False, "skipped": True}
    if probe_api and not missing:
        probe = await connectivity_probe(config)
    elif missing:
        probe = {
            "ok": False,
            "reachable": False,
            "authentication": "missing",
            "reason": "Missing: " + ", ".join(missing),
            "suggested_fix": "Populate missing environment variables in .env",
            "config": _safe_config_view(config),
        }
    elif not probe_api and not missing:
        probe = {
            "ok": True,
            "reachable": None,
            "authentication": "deferred",
            "skipped": True,
            "reason": "Connectivity probe skipped",
            "config": _safe_config_view(config),
        }

    healthy = bool(env_ok and not missing and (probe.get("ok") or probe.get("skipped")))
    report = {
        "healthy": healthy,
        "env_file_exists": env_ok,
        "env_file_path": env_path,
        "provider": settings.get("provider") or "unknown",
        "model": config.get("display_model") or config.get("model") or "",
        "deployment": config.get("model") or "",
        "endpoint": config.get("api_base_url") or "",
        "authentication": probe.get("authentication") or ("missing" if missing else "unknown"),
        "api_reachable": bool(probe.get("reachable")),
        "configuration_valid": not missing and bool(config.get("api_key")),
        "startup_verification_passed": healthy,
        "missing": missing,
        "require_llm": settings.get("require_llm", True),
        "probe": probe,
        "config": _safe_config_view(config),
        "banner": _format_banner(healthy, settings, config, probe, missing, env_ok),
    }
    global _LAST_VERIFY
    _LAST_VERIFY = report
    if healthy:
        logger.info(report["banner"])
    else:
        logger.error(report["banner"])
    return report


def _format_banner(
    healthy: bool,
    settings: dict[str, Any],
    config: dict[str, Any],
    probe: dict[str, Any],
    missing: list[str],
    env_ok: bool,
) -> str:
    if healthy:
        return (
            "\n======== LLM Provider Loaded ========\n"
            f"Provider Name: {settings.get('provider')}\n"
            f"Model: {config.get('display_model') or config.get('model')}\n"
            f"Deployment: {config.get('model')}\n"
            f"Endpoint: {config.get('api_base_url')}\n"
            f"Authentication Success: {probe.get('authentication')}\n"
            f"API Reachable: {probe.get('reachable')}\n"
            f"Configuration Valid: True\n"
            f"Startup Verification Passed: True\n"
            "=====================================\n"
        )
    return (
        "\n======== LLM Configuration Failed ========\n"
        f"Reason: {probe.get('reason') or ('Missing env: ' + ', '.join(missing))}\n"
        f"Environment Variable Missing: {', '.join(missing) if missing else 'none listed'}\n"
        f".env exists: {env_ok}\n"
        f"Suggested Fix: {probe.get('suggested_fix') or 'Fix LLM settings in .env and restart.'}\n"
        f"Current Configuration: {_safe_config_view(config)}\n"
        "==========================================\n"
    )


def assert_llm_ready_or_raise() -> dict[str, Any]:
    """Synchronous gate using last verification or quick resolve."""
    report = last_verification()
    settings = rewrite_settings()
    if not settings.get("require_llm", True):
        return report or {"healthy": False, "require_llm": False}
    if report.get("healthy"):
        return report
    config = resolve_llm_config_safe()
    if config.get("api_key") and config.get("api_base_url") and config.get("model"):
        # Allow generation attempt; connectivity may still fail per-request.
        return {
            "healthy": True,
            "deferred_probe": True,
            "config": _safe_config_view(config),
            "require_llm": True,
        }
    raise RuntimeError(
        "LLM Configuration Failed. "
        f"Missing credentials. Suggested Fix: set Azure/OpenAI vars in .env. "
        f"Current: {_safe_config_view(config)}"
    )
