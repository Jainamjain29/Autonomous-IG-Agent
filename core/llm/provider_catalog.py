"""Plain provider catalog, mapping helpers, and live model discovery."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import requests

from core.llm.providers import redact_secrets
from core.llm.url_safety import (
    UnsafeURLError,
    is_builtin_catalog_url,
    validate_custom_base_url,
)

_MAX_CUSTOM_TIMEOUT_S = 15


@dataclass(frozen=True)
class ProviderSpec:
    """Metadata describing a user-facing LLM provider choice."""

    id: str
    label: str
    base_url: str
    key_env: str
    supports_json_mode: bool = True
    supports_thinking_level: bool = False
    token_limit_field: str = "max_tokens"


PROVIDER_CATALOG: Tuple[ProviderSpec, ...] = (
    ProviderSpec(
        id="gemini",
        label="Gemini",
        base_url="https://generativelanguage.googleapis.com",
        key_env="GEMINI_API_KEY",
        supports_json_mode=True,
        supports_thinking_level=True,
        token_limit_field="maxOutputTokens",
    ),
    ProviderSpec(
        id="openai",
        label="ChatGPT (OpenAI)",
        base_url="https://api.openai.com/v1",
        key_env="OPENAI_API_KEY",
        supports_json_mode=True,
        supports_thinking_level=False,
        token_limit_field="max_completion_tokens",
    ),
    ProviderSpec(
        id="deepseek",
        label="DeepSeek",
        base_url="https://api.deepseek.com/v1",
        key_env="DEEPSEEK_API_KEY",
        supports_json_mode=True,
        supports_thinking_level=False,
        token_limit_field="max_tokens",
    ),
    ProviderSpec(
        id="claude",
        label="Claude",
        base_url="https://api.anthropic.com/v1",
        key_env="ANTHROPIC_API_KEY",
        supports_json_mode=False,
        supports_thinking_level=False,
        token_limit_field="max_tokens",
    ),
    ProviderSpec(
        id="groq",
        label="Groq",
        base_url="https://api.groq.com/openai/v1",
        key_env="GROQ_API_KEY",
        supports_json_mode=True,
        supports_thinking_level=False,
        token_limit_field="max_tokens",
    ),
    ProviderSpec(
        id="custom",
        label="Custom",
        base_url="",
        key_env="CUSTOM_API_KEY",
        supports_json_mode=True,
        supports_thinking_level=False,
        token_limit_field="max_tokens",
    ),
)

PROVIDER_SPECS: Dict[str, ProviderSpec] = {spec.id: spec for spec in PROVIDER_CATALOG}
PROVIDER_CHOICES: Tuple[str, ...] = tuple(spec.id for spec in PROVIDER_CATALOG)
PROVIDER_LABELS: Dict[str, str] = {spec.id: spec.label for spec in PROVIDER_CATALOG}
LABEL_TO_PROVIDER: Dict[str, str] = {spec.label: spec.id for spec in PROVIDER_CATALOG}

THINKING_LEVEL_OPTIONS: Dict[str, str] = {
    "Default / unset": "",
    "minimal": "minimal",
    "low": "low",
    "medium": "medium",
    "high": "high",
    "xhigh": "xhigh",
}

_HOST_TO_CHOICE: Tuple[Tuple[str, str], ...] = (
    ("api.openai.com", "openai"),
    ("api.deepseek.com", "deepseek"),
    ("api.groq.com", "groq"),
    ("api.anthropic.com", "claude"),
)

_MAX_MODEL_PAGES = 20


def get_provider_spec(choice: str) -> Optional[ProviderSpec]:
    """Return the ProviderSpec for a plain provider id, or None if unknown."""
    key = (choice or "").strip().lower()
    return PROVIDER_SPECS.get(key)


def _extract_hostname(base_url: Optional[str]) -> str:
    raw = (base_url or "").strip()
    if not raw:
        return ""
    candidate = raw if "://" in raw else f"https://{raw}"
    try:
        return (urlparse(candidate).hostname or "").lower()
    except Exception:
        return ""


def resolve_provider_choice(provider: Optional[str], base_url: Optional[str] = None) -> str:
    """Map a stored provider (including legacy 'openai_compat') to a plain UI choice."""
    prov = (provider or "").strip().lower()
    if not prov:
        return "gemini"
    if prov == "gemini":
        return "gemini"
    if prov == "fake":
        return "fake"
    if prov == "anthropic":
        return "claude"
    if prov in PROVIDER_SPECS:
        return prov
    if prov == "openai_compat":
        host = _extract_hostname(base_url)
        for known_host, choice_id in _HOST_TO_CHOICE:
            if host == known_host or host.endswith(f".{known_host}"):
                return choice_id
        return "custom"
    return "custom"


def normalize_storage_provider(choice: str) -> str:
    """Map a plain UI provider choice to a value accepted by core.settings.service.VALID_PROVIDERS.

    core.settings.service.VALID_PROVIDERS currently allows {'gemini', 'openai_compat', 'fake'}.
    """
    clean = (choice or "").strip().lower()
    if clean == "gemini":
        return "gemini"
    if clean == "fake":
        return "fake"
    if clean in ("openai", "deepseek", "claude", "groq", "custom", "openai_compat", "anthropic"):
        return "openai_compat"
    raise ValueError(f"Unsupported provider choice: '{choice}'")


def fetch_provider_models(
    provider_choice: str,
    api_key: str,
    base_url: Optional[str] = None,
    timeout_s: int = 15,
) -> List[str]:
    """Fetch and return sorted unique model IDs from a provider's live models endpoint.

    API keys are always sent via HTTP headers (never query parameters) and redacted
    from any error message raised.
    """
    key = (api_key or "").strip() if isinstance(api_key, str) else ""
    if not key:
        raise ValueError("API key is required to load available models.")

    choice = resolve_provider_choice(provider_choice, base_url=base_url)
    if choice == "fake":
        raise ValueError("Model discovery is not supported for the 'fake' provider.")

    spec = PROVIDER_SPECS.get(choice)
    label = spec.label if spec else choice
    secrets = (key,)

    effective_base = (base_url or (spec.base_url if spec else "")).strip()
    is_custom = choice == "custom" or (
        bool(effective_base) and not is_builtin_catalog_url(effective_base)
    )
    if is_custom:
        if not effective_base:
            raise ValueError(f"Base URL is required to load models for {label}.")
        effective_base = validate_custom_base_url(effective_base)
        effective_timeout = min(int(timeout_s), _MAX_CUSTOM_TIMEOUT_S)
    else:
        effective_timeout = timeout_s

    if choice == "gemini":
        return _fetch_gemini_models(
            key=key,
            base_url=effective_base or PROVIDER_SPECS["gemini"].base_url,
            timeout_s=effective_timeout,
            secrets=secrets,
            is_custom=is_custom,
        )
    if choice == "claude":
        return _fetch_claude_models(
            key=key,
            base_url=effective_base or PROVIDER_SPECS["claude"].base_url,
            timeout_s=effective_timeout,
            secrets=secrets,
            is_custom=is_custom,
        )
    if not effective_base:
        raise ValueError(f"Base URL is required to load models for {label}.")
    return _fetch_openai_compat_models(
        label=label,
        key=key,
        base_url=effective_base,
        timeout_s=effective_timeout,
        secrets=secrets,
        is_custom=is_custom,
    )


def _get_models_response(
    *,
    label: str,
    url: str,
    headers: Dict[str, str],
    params: Optional[Dict[str, Any]],
    timeout_s: int,
    secrets: Tuple[str, ...],
    is_custom: bool,
) -> Any:
    req_kwargs: Dict[str, Any] = {"headers": headers, "timeout": timeout_s}
    if params:
        req_kwargs["params"] = params
    if is_custom:
        req_kwargs["allow_redirects"] = False
    try:
        resp = requests.get(url, **req_kwargs)
    except Exception as exc:
        raise RuntimeError(
            redact_secrets(f"Failed to load models from {label}: {exc}", secrets)
        ) from None
    if is_custom and 300 <= getattr(resp, "status_code", 0) < 400:
        raise UnsafeURLError("Redirects are not allowed for custom provider URLs.")
    return resp


def _raise_http_error(label: str, resp: Any, secrets: Tuple[str, ...]) -> None:
    status = getattr(resp, "status_code", "unknown")
    body = getattr(resp, "text", "")
    snippet = str(body).strip()[:300] if body else ""
    detail = f": {snippet}" if snippet else ""
    raise RuntimeError(redact_secrets(f"Failed to load models from {label} (HTTP {status}){detail}", secrets))


def _fetch_gemini_models(
    *,
    key: str,
    base_url: str,
    timeout_s: int,
    secrets: Tuple[str, ...],
    is_custom: bool = False,
) -> List[str]:
    clean_base = base_url.rstrip("/")
    url = f"{clean_base}/models" if clean_base.endswith("/v1beta") else f"{clean_base}/v1beta/models"
    headers = {"x-goog-api-key": key}

    models: List[str] = []
    page_token: Optional[str] = None
    for _ in range(_MAX_MODEL_PAGES):
        params: Dict[str, Any] = {"pageSize": 200}
        if page_token:
            params["pageToken"] = page_token
        resp = _get_models_response(
            label="Gemini",
            url=url,
            headers=headers,
            params=params,
            timeout_s=timeout_s,
            secrets=secrets,
            is_custom=is_custom,
        )
        if resp.status_code != 200:
            _raise_http_error("Gemini", resp, secrets)
        try:
            data = resp.json()
        except Exception as exc:
            raise RuntimeError(
                redact_secrets(f"Invalid JSON response from Gemini models endpoint: {exc}", secrets)
            ) from None
        for entry in data.get("models", []) if isinstance(data, dict) else []:
            if not isinstance(entry, dict):
                continue
            name = str(entry.get("name", "")).strip()
            if name.startswith("models/"):
                name = name[len("models/") :]
            if name:
                models.append(name)
        next_token = data.get("nextPageToken") if isinstance(data, dict) else None
        if not next_token or not isinstance(next_token, str):
            break
        page_token = next_token

    return sorted(set(models))


def _fetch_claude_models(
    *,
    key: str,
    base_url: str,
    timeout_s: int,
    secrets: Tuple[str, ...],
    is_custom: bool = False,
) -> List[str]:
    url = f"{base_url.rstrip('/')}/models"
    headers = {
        "x-api-key": key,
        "anthropic-version": "2023-06-01",
    }

    models: List[str] = []
    after_id: Optional[str] = None
    for _ in range(_MAX_MODEL_PAGES):
        params: Optional[Dict[str, Any]] = {"after_id": after_id} if after_id else None
        resp = _get_models_response(
            label="Claude",
            url=url,
            headers=headers,
            params=params,
            timeout_s=timeout_s,
            secrets=secrets,
            is_custom=is_custom,
        )
        if resp.status_code != 200:
            _raise_http_error("Claude", resp, secrets)
        try:
            data = resp.json()
        except Exception as exc:
            raise RuntimeError(
                redact_secrets(f"Invalid JSON response from Claude models endpoint: {exc}", secrets)
            ) from None
        for entry in data.get("data", []) if isinstance(data, dict) else []:
            if not isinstance(entry, dict):
                continue
            model_id = str(entry.get("id", "")).strip()
            if model_id:
                models.append(model_id)
        if isinstance(data, dict) and data.get("has_more") is True:
            last_id = data.get("last_id")
            if isinstance(last_id, str) and last_id:
                after_id = last_id
                continue
        break

    return sorted(set(models))


def _fetch_openai_compat_models(
    *,
    label: str,
    key: str,
    base_url: str,
    timeout_s: int,
    secrets: Tuple[str, ...],
    is_custom: bool = False,
) -> List[str]:
    url = f"{base_url.rstrip('/')}/models"
    headers = {"Authorization": f"Bearer {key}"}

    resp = _get_models_response(
        label=label,
        url=url,
        headers=headers,
        params=None,
        timeout_s=timeout_s,
        secrets=secrets,
        is_custom=is_custom,
    )
    if resp.status_code != 200:
        _raise_http_error(label, resp, secrets)
    try:
        data = resp.json()
    except Exception as exc:
        raise RuntimeError(
            redact_secrets(f"Invalid JSON response from {label} models endpoint: {exc}", secrets)
        ) from None

    models: List[str] = []
    entries = data.get("data", []) if isinstance(data, dict) else []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        model_id = str(entry.get("id", "")).strip()
        if model_id:
            models.append(model_id)
    return sorted(set(models))
