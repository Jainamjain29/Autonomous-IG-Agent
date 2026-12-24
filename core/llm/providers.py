"""LLM Provider implementations using plain requests.

Supported providers:
- gemini: Direct REST call to Generative Language API using GEMINI_API_KEY
- openai_compat: Chat completions endpoint (OpenAI, DeepSeek, Groq, OpenRouter, Ollama)
- fake: In-memory test provider using FakeLLM registry
- litellm: Optional, only loaded if package is already installed (not installed by default)
"""
from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Dict, List, Optional, Sequence, Tuple

import requests
from core.env import load_project_env

_SECRET_PATTERNS: Tuple[Tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"([?&]key=)[^&\s]+"), r"\1***REDACTED***"),
    (re.compile(r"AQ\.[A-Za-z0-9._-]{16,}"), "***REDACTED***"),
    (re.compile(r"AIza[A-Za-z0-9_-]{20,}"), "***REDACTED***"),
    (re.compile(r"sk-[A-Za-z0-9_-]{20,}"), "***REDACTED***"),
)

_RETRY_DELAY_NUM_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*s?\s*$", re.IGNORECASE)
_RETRY_IN_TEXT_RE = re.compile(
    r"retry(?:\s+after|\s+in)?\s+(\d+(?:\.\d+)?)\s*s(?:ec(?:ond)?s?)?",
    re.IGNORECASE,
)


def redact_secrets(text: str, extra_secrets: Sequence[str] = ()) -> str:
    """Strip explicit secret values and common API key patterns from error/log text."""
    if text is None:
        return ""
    sanitized = str(text)
    unique_secrets = sorted(
        {str(s) for s in extra_secrets if s},
        key=len,
        reverse=True,
    )
    for secret in unique_secrets:
        sanitized = sanitized.replace(secret, "***REDACTED***")
    for pattern, repl in _SECRET_PATTERNS:
        sanitized = pattern.sub(repl, sanitized)
    return sanitized


def parse_retry_after_seconds(
    resp_headers: Any = None,
    resp_text: str = "",
    resp_json: Any = None,
) -> Optional[float]:
    """Extract a server-suggested retry delay (seconds) from HTTP 429 headers or body."""
    # 1. Check Retry-After header (case-insensitive)
    if resp_headers and hasattr(resp_headers, "items"):
        for k, v in resp_headers.items():
            if str(k).lower() == "retry-after" and v is not None:
                raw_hdr = str(v).strip()
                try:
                    val = float(raw_hdr)
                    if val >= 0:
                        return val
                except ValueError:
                    try:
                        dt = parsedate_to_datetime(raw_hdr)
                        if dt.tzinfo is None:
                            dt = dt.replace(tzinfo=timezone.utc)
                        delta = (dt - datetime.now(timezone.utc)).total_seconds()
                        return max(0.0, delta)
                    except Exception:
                        pass

    # 2. Check JSON body error.details[].retryDelay
    data = resp_json
    if data is None and resp_text:
        try:
            data = json.loads(resp_text)
        except Exception:
            data = None

    message_texts: List[str] = []
    if isinstance(data, dict):
        err_obj = data.get("error")
        if isinstance(err_obj, dict):
            details = err_obj.get("details")
            if isinstance(details, list):
                for detail in details:
                    if isinstance(detail, dict) and detail.get("retryDelay") is not None:
                        m = _RETRY_DELAY_NUM_RE.match(str(detail["retryDelay"]))
                        if m:
                            val = float(m.group(1))
                            if val >= 0:
                                return val
            msg = err_obj.get("message")
            if isinstance(msg, str) and msg:
                message_texts.append(msg)

    if resp_text:
        message_texts.append(str(resp_text))

    # 3. Check message text like "retry in 12.3s"
    for msg in message_texts:
        match = _RETRY_IN_TEXT_RE.search(msg)
        if match:
            try:
                val = float(match.group(1))
                if val >= 0:
                    return val
            except ValueError:
                pass

    return None


class LLMError(Exception):
    """Base exception for all LLM gateway errors."""
    pass


class RetryableLLMError(LLMError):
    """Exception for transient errors (rate limit, timeout, server errors) that should be retried."""
    pass


class LLMRateLimitError(RetryableLLMError):
    """Exception for HTTP 429 rate limits, carrying an optional retry delay in seconds."""

    def __init__(self, message: str, retry_after_s: Optional[float] = None) -> None:
        super().__init__(message)
        self.retry_after_s = retry_after_s


def _call_gemini_rest(
    model: str,
    messages: List[Dict[str, str]],
    *,
    temperature: float = 0.7,
    timeout_s: int = 30,
    expect_json: bool = False,
    api_key: Optional[str] = None,
    max_tokens: Optional[int] = None,
) -> Tuple[str, int, int]:
    """Execute REST call to Google Gemini generateContent."""
    load_project_env()
    key = api_key or os.getenv("GEMINI_API_KEY")
    if not key:
        raise LLMError("GEMINI_API_KEY is not set in environment or .env")

    secrets = (key,)
    # Format model name (e.g. models/gemini-2.5-flash)
    clean_model = model.replace("models/", "")
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{clean_model}:generateContent"

    # Separate system instruction from user/model contents
    system_instruction = None
    contents = []

    for msg in messages:
        role = msg.get("role", "user")
        content = msg.get("content", "")
        if role == "system":
            system_instruction = {"parts": [{"text": content}]}
        else:
            gemini_role = "model" if role in ("assistant", "model") else "user"
            contents.append({"role": gemini_role, "parts": [{"text": content}]})

    if not contents:
        contents.append({"role": "user", "parts": [{"text": "Hello"}]})

    generation_config: Dict[str, Any] = {
        "temperature": temperature,
    }
    if max_tokens is not None:
        generation_config["maxOutputTokens"] = int(max_tokens)
    if expect_json:
        generation_config["responseMimeType"] = "application/json"

    payload: Dict[str, Any] = {
        "contents": contents,
        "generationConfig": generation_config,
    }
    if system_instruction:
        payload["systemInstruction"] = system_instruction

    headers = {
        "Content-Type": "application/json",
        "x-goog-api-key": key,
    }

    try:
        resp = requests.post(
            url,
            json=payload,
            headers=headers,
            timeout=timeout_s,
        )
    except (requests.Timeout, requests.ConnectionError) as e:
        raise RetryableLLMError(
            redact_secrets(f"Gemini connection/timeout error: {e}", secrets)
        ) from None

    if resp.status_code == 429:
        retry_after_s = parse_retry_after_seconds(
            resp_headers=getattr(resp, "headers", None),
            resp_text=resp.text,
        )
        raise LLMRateLimitError(
            redact_secrets(f"Gemini rate limit (429): {resp.text}", secrets),
            retry_after_s=retry_after_s,
        )
    if resp.status_code >= 500:
        raise RetryableLLMError(
            redact_secrets(f"Gemini server error ({resp.status_code}): {resp.text}", secrets)
        )
    if resp.status_code != 200:
        raise LLMError(
            redact_secrets(f"Gemini API error ({resp.status_code}): {resp.text}", secrets)
        )

    data = resp.json()
    candidates = data.get("candidates", [])
    if not candidates:
        raise LLMError(redact_secrets(f"Gemini returned empty candidates: {data}", secrets))

    content_obj = candidates[0].get("content", {})
    parts = content_obj.get("parts", [])
    if not parts or "text" not in parts[0]:
        raise LLMError(redact_secrets(f"Gemini returned no text parts: {data}", secrets))

    text = parts[0]["text"]
    usage = data.get("usageMetadata", {})
    tokens_in = int(usage.get("promptTokenCount", 0))
    tokens_out = int(usage.get("candidatesTokenCount", 0)) + int(usage.get("thoughtsTokenCount", 0))

    return text, tokens_in, tokens_out


def _call_openai_compat_rest(
    model: str,
    messages: List[Dict[str, str]],
    *,
    temperature: float = 0.7,
    timeout_s: int = 30,
    expect_json: bool = False,
    base_url: Optional[str] = None,
    api_key: Optional[str] = None,
    max_tokens: Optional[int] = None,
) -> Tuple[str, int, int]:
    """Execute chat completions against an OpenAI-compatible endpoint."""
    load_project_env()
    url_base = base_url or os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1")
    url = f"{url_base.rstrip('/')}/chat/completions"
    key = api_key or os.getenv("OPENAI_API_KEY", "")
    if not key and ("anthropic" in url_base.lower() or "claude" in model.lower()):
        key = os.getenv("ANTHROPIC_API_KEY", "")
    secrets = (key,) if key else ()

    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
        headers["x-api-key"] = key
        headers["anthropic-version"] = "2023-06-01"

    payload: Dict[str, Any] = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
    }
    if max_tokens is not None:
        payload["max_tokens"] = int(max_tokens)
    if expect_json:
        payload["response_format"] = {"type": "json_object"}

    try:
        resp = requests.post(url, json=payload, headers=headers, timeout=timeout_s)
    except (requests.Timeout, requests.ConnectionError) as e:
        raise RetryableLLMError(
            redact_secrets(f"OpenAI-compat connection/timeout error: {e}", secrets)
        ) from None

    if resp.status_code == 429:
        retry_after_s = parse_retry_after_seconds(
            resp_headers=getattr(resp, "headers", None),
            resp_text=resp.text,
        )
        raise LLMRateLimitError(
            redact_secrets(f"OpenAI-compat rate limit (429): {resp.text}", secrets),
            retry_after_s=retry_after_s,
        )
    if resp.status_code >= 500:
        raise RetryableLLMError(
            redact_secrets(f"OpenAI-compat server error ({resp.status_code}): {resp.text}", secrets)
        )
    if resp.status_code != 200:
        raise LLMError(
            redact_secrets(f"OpenAI-compat API error ({resp.status_code}): {resp.text}", secrets)
        )

    data = resp.json()
    choices = data.get("choices", [])
    if not choices:
        raise LLMError(redact_secrets(f"OpenAI-compat returned no choices: {data}", secrets))

    text = choices[0].get("message", {}).get("content", "")
    usage = data.get("usage", {})
    tokens_in = int(usage.get("prompt_tokens", 0))
    tokens_out = int(usage.get("completion_tokens", 0))

    return text, tokens_in, tokens_out


def _call_fake(
    agent: str,
    model: str,
    messages: List[Dict[str, str]],
    expect_json: bool = False,
) -> Tuple[str, int, int]:
    """In-memory fake provider for automated unit tests."""
    from core.testing import FakeLLM
    return FakeLLM.get_instance().call(agent, model, messages, expect_json=expect_json)


def _call_litellm(
    model: str,
    messages: List[Dict[str, str]],
    *,
    temperature: float = 0.7,
    timeout_s: int = 30,
    expect_json: bool = False,
    **kwargs: Any,
) -> Tuple[str, int, int]:
    """Optional litellm integration: only loaded if litellm package is already installed."""
    try:
        import litellm  # type: ignore
    except ImportError:
        raise LLMError(
            "litellm backend requested but litellm package is not installed. "
            "Please use gemini or openai_compat providers."
        )

    secrets = tuple(str(v) for k, v in kwargs.items() if "key" in k.lower() and v)
    response_format = {"type": "json_object"} if expect_json else None
    try:
        response = litellm.completion(
            model=model,
            messages=messages,
            temperature=temperature,
            timeout=timeout_s,
            response_format=response_format,
            **kwargs,
        )
    except Exception as e:
        raise LLMError(redact_secrets(f"litellm completion failed: {e}", secrets)) from None

    text = response.choices[0].message.content or ""
    usage = getattr(response, "usage", None)
    tokens_in = getattr(usage, "prompt_tokens", 0) if usage else 0
    tokens_out = getattr(usage, "completion_tokens", 0) if usage else 0
    return text, tokens_in, tokens_out


def execute_provider_call(
    provider: str,
    model: str,
    agent: str,
    messages: List[Dict[str, str]],
    *,
    temperature: float = 0.7,
    timeout_s: int = 30,
    expect_json: bool = False,
    **kwargs: Any,
) -> Tuple[str, int, int]:
    """Route call to the selected provider."""
    provider_clean = provider.lower()
    if provider_clean == "gemini":
        return _call_gemini_rest(
            model=model,
            messages=messages,
            temperature=temperature,
            timeout_s=timeout_s,
            expect_json=expect_json,
            api_key=kwargs.get("api_key"),
            max_tokens=kwargs.get("max_tokens"),
        )
    elif provider_clean in ("openai_compat", "openai"):
        return _call_openai_compat_rest(
            model=model,
            messages=messages,
            temperature=temperature,
            timeout_s=timeout_s,
            expect_json=expect_json,
            base_url=kwargs.get("base_url"),
            api_key=kwargs.get("api_key"),
            max_tokens=kwargs.get("max_tokens"),
        )
    elif provider_clean == "fake":
        return _call_fake(
            agent=agent,
            model=model,
            messages=messages,
            expect_json=expect_json,
        )
    elif provider_clean == "litellm":
        return _call_litellm(
            model=model,
            messages=messages,
            temperature=temperature,
            timeout_s=timeout_s,
            expect_json=expect_json,
            **kwargs,
        )
    else:
        raise LLMError(redact_secrets(f"Unsupported provider: {provider}"))
