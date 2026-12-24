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
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Dict, List, Optional, Sequence, Tuple

from urllib.parse import urlparse

import requests
from core.env import load_project_env
from core.llm.url_safety import (
    UnsafeURLError,
    is_builtin_catalog_url,
    validate_custom_base_url,
)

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
_DAILY_QUOTA_RE = re.compile(
    r"(?:perday|per_day|\bper\s+day\b|free_tier_requests|generaterequestsperday|"
    r"requestsperday|tokensperday|\bdaily\s+quota\b|\bdaily\s+limit\b|"
    r"insufficient_quota)",
    re.IGNORECASE,
)
_GEMINI_THINKING_LEVEL_RE = re.compile(
    r"^(?:models/)?gemini-(?:3|4|helium|neon|carbon|hydrogen)",
    re.IGNORECASE,
)
_GEMINI_NO_THINKING_RE = re.compile(
    r"(?:image|tts|live|embedding|omni)",
    re.IGNORECASE,
)
_OPENAI_REASONING_RE = re.compile(
    r"^(?:openai/)?(?:o1|o3|o4|gpt-5)(?:$|[-._])",
    re.IGNORECASE,
)
_OPENAI_NO_TEMP_RE = re.compile(
    r"^(?:openai/)?(?:o1|o3|o4)(?:$|[-._])",
    re.IGNORECASE,
)

_IST_TZ = timezone(timedelta(hours=5, minutes=30))
_OPENAI_COMPAT_DEFAULT_URLS: Dict[str, str] = {
    "openai": "https://api.openai.com/v1",
    "deepseek": "https://api.deepseek.com/v1",
    "groq": "https://api.groq.com/openai/v1",
}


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


def is_daily_quota_error(
    status_code: int,
    body_text: str = "",
    response_json: Any = None,
) -> bool:
    """Return True if an HTTP 429 response indicates a daily or exhausted account quota."""
    if int(status_code) != 429:
        return False
    chunks: List[str] = []
    if body_text:
        chunks.append(str(body_text))
    if response_json is not None:
        try:
            chunks.append(json.dumps(response_json))
        except Exception:
            chunks.append(str(response_json))
    if not chunks:
        return False
    combined = "\n".join(chunks)
    return bool(_DAILY_QUOTA_RE.search(combined))


def format_reset_ist(
    retry_after_s: Optional[float],
    now_utc: Optional[datetime] = None,
) -> Tuple[str, str]:
    """Return (reset_at_utc_iso, reset_ist_12h) for a rate-limit retry delay."""
    now = now_utc if now_utc is not None else datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    else:
        now = now.astimezone(timezone.utc)

    if retry_after_s is None:
        reset_utc = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    else:
        delay_s = max(0.0, float(retry_after_s))
        reset_utc = (now + timedelta(seconds=delay_s)).replace(microsecond=0)

    reset_at_utc = reset_utc.isoformat()
    ist_dt = reset_utc.astimezone(_IST_TZ)
    time_part = ist_dt.strftime("%I:%M %p").lstrip("0")
    reset_ist = f"{ist_dt.day} {ist_dt.strftime('%b %Y')}, {time_part} IST"
    return reset_at_utc, reset_ist


def supports_gemini_thinking_level(model: str) -> bool:
    """Return True only for Gemini 3 / Gemini 4+ models that support thinkingConfig.thinkingLevel."""
    if not model:
        return False
    clean = str(model).strip().lower()
    if _GEMINI_NO_THINKING_RE.search(clean):
        return False
    return bool(_GEMINI_THINKING_LEVEL_RE.match(clean))


def _is_openai_reasoning_model(model: str) -> bool:
    """Return True for OpenAI reasoning/GPT-5 models that require max_completion_tokens."""
    return bool(_OPENAI_REASONING_RE.match(str(model or "").strip()))


def _is_openai_no_temp_model(model: str) -> bool:
    """Return True for OpenAI o-series reasoning models that reject temperature."""
    return bool(_OPENAI_NO_TEMP_RE.match(str(model or "").strip()))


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
    """Exception for HTTP 429 rate limits, carrying optional retry delay and daily-quota metadata."""

    def __init__(
        self,
        message: str,
        retry_after_s: Optional[float] = None,
        *,
        is_daily_quota: bool = False,
        reset_at_utc: Optional[str] = None,
        reset_ist: Optional[str] = None,
        model: Optional[str] = None,
    ) -> None:
        super().__init__(message)
        self.retry_after_s = retry_after_s
        self.is_daily_quota = bool(is_daily_quota)
        self.reset_at_utc = reset_at_utc
        self.reset_ist = reset_ist
        self.model = model


class LLMQuotaExhaustedError(LLMError):
    """Raised when daily or long-wait quota limits are exhausted and the run should pause."""

    def __init__(
        self,
        message: str,
        *,
        retry_after_s: Optional[float] = None,
        is_daily_quota: bool = False,
        reset_at_utc: Optional[str] = None,
        reset_ist: Optional[str] = None,
        model: Optional[str] = None,
    ) -> None:
        super().__init__(message)
        self.retry_after_s = retry_after_s
        self.is_daily_quota = bool(is_daily_quota)
        self.reset_at_utc = reset_at_utc
        self.reset_ist = reset_ist
        self.model = model


class LLMTruncatedError(LLMError):
    """Raised when the provider stops due to reaching the maximum output token limit."""

    def __init__(
        self,
        message: str,
        *,
        tokens_in: int = 0,
        tokens_out: int = 0,
        model: Optional[str] = None,
        partial_text: str = "",
    ) -> None:
        super().__init__(message)
        self.tokens_in = int(tokens_in)
        self.tokens_out = int(tokens_out)
        self.model = model
        self.partial_text = partial_text


def _raise_rate_limit_error(
    provider_label: str,
    resp: Any,
    *,
    model: Optional[str],
    secrets: Sequence[str],
) -> None:
    resp_text = getattr(resp, "text", "") or ""
    try:
        err_json = resp.json()
    except Exception:
        err_json = None
    retry_after_s = parse_retry_after_seconds(
        resp_headers=getattr(resp, "headers", None),
        resp_text=resp_text,
        resp_json=err_json,
    )
    is_daily = is_daily_quota_error(429, resp_text, err_json)
    reset_at_utc: Optional[str] = None
    reset_ist: Optional[str] = None
    if is_daily or (retry_after_s is not None and retry_after_s > 60.0):
        reset_at_utc, reset_ist = format_reset_ist(retry_after_s)
    raise LLMRateLimitError(
        redact_secrets(f"{provider_label} rate limit (429): {resp_text}", secrets),
        retry_after_s=retry_after_s,
        is_daily_quota=is_daily,
        reset_at_utc=reset_at_utc,
        reset_ist=reset_ist,
        model=model,
    )


def _call_gemini_rest(
    model: str,
    messages: List[Dict[str, str]],
    *,
    temperature: float = 0.7,
    timeout_s: int = 30,
    expect_json: bool = False,
    api_key: Optional[str] = None,
    max_tokens: Optional[int] = None,
    thinking_level: Optional[str] = None,
) -> Tuple[str, int, int]:
    """Execute REST call to Google Gemini generateContent."""
    load_project_env()
    key = os.getenv("GEMINI_API_KEY") if api_key is None else api_key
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
    if (
        thinking_level is not None
        and str(thinking_level).strip()
        and supports_gemini_thinking_level(clean_model)
    ):
        generation_config["thinkingConfig"] = {
            "thinkingLevel": str(thinking_level).strip().lower(),
        }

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
        _raise_rate_limit_error("Gemini", resp, model=clean_model, secrets=secrets)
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

    cand0 = candidates[0]
    content_obj = cand0.get("content", {})
    parts = content_obj.get("parts", [])
    text = parts[0]["text"] if (parts and isinstance(parts[0], dict) and "text" in parts[0]) else ""

    usage = data.get("usageMetadata", {})
    tokens_in = int(usage.get("promptTokenCount", 0))
    tokens_out = int(usage.get("candidatesTokenCount", 0)) + int(usage.get("thoughtsTokenCount", 0))

    finish_reason = cand0.get("finishReason")
    if finish_reason == "MAX_TOKENS":
        raise LLMTruncatedError(
            redact_secrets(f"Gemini response truncated (MAX_TOKENS) for model {clean_model}", secrets),
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            model=clean_model,
            partial_text=text,
        )

    if not parts or not isinstance(parts[0], dict) or "text" not in parts[0]:
        raise LLMError(redact_secrets(f"Gemini returned no text parts: {data}", secrets))

    return text, tokens_in, tokens_out


def _call_anthropic_rest(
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
    """Execute REST call to Anthropic's native Messages API (/v1/messages)."""
    load_project_env()
    url_base = (base_url or "https://api.anthropic.com/v1").rstrip("/")
    is_custom = not is_builtin_catalog_url(url_base)
    if is_custom:
        url_base = validate_custom_base_url(url_base).rstrip("/")
    if url_base.endswith("/messages"):
        url = url_base
    elif url_base.endswith("/v1"):
        url = f"{url_base}/messages"
    else:
        url = f"{url_base}/v1/messages"

    key = os.getenv("ANTHROPIC_API_KEY", "") if api_key is None else api_key
    secrets = (key,) if key else ()

    headers = {
        "Content-Type": "application/json",
        "anthropic-version": "2023-06-01",
    }
    if key:
        headers["x-api-key"] = key

    system_parts: List[str] = []
    anthropic_messages: List[Dict[str, str]] = []
    for msg in messages:
        role = msg.get("role", "user")
        content = msg.get("content", "")
        if role == "system":
            if content:
                system_parts.append(str(content))
        else:
            mapped_role = "assistant" if role in ("assistant", "model") else "user"
            anthropic_messages.append({"role": mapped_role, "content": str(content)})

    if not anthropic_messages:
        anthropic_messages.append({"role": "user", "content": "Hello"})

    payload: Dict[str, Any] = {
        "model": model,
        "messages": anthropic_messages,
        "max_tokens": int(max_tokens) if max_tokens is not None else 4096,
    }
    if temperature is not None:
        payload["temperature"] = temperature
    if system_parts:
        payload["system"] = "\n\n".join(system_parts)

    post_kwargs: Dict[str, Any] = {"json": payload, "headers": headers, "timeout": timeout_s}
    if is_custom:
        post_kwargs["allow_redirects"] = False
    try:
        resp = requests.post(url, **post_kwargs)
    except (requests.Timeout, requests.ConnectionError) as e:
        raise RetryableLLMError(
            redact_secrets(f"Anthropic connection/timeout error: {e}", secrets)
        ) from None

    if is_custom and 300 <= getattr(resp, "status_code", 0) < 400:
        raise UnsafeURLError("Redirects are not allowed for custom provider URLs.")
    if resp.status_code == 429:
        _raise_rate_limit_error("Anthropic", resp, model=model, secrets=secrets)
    if resp.status_code >= 500:
        raise RetryableLLMError(
            redact_secrets(f"Anthropic server error ({resp.status_code}): {resp.text}", secrets)
        )
    if resp.status_code != 200:
        raise LLMError(
            redact_secrets(f"Anthropic API error ({resp.status_code}): {resp.text}", secrets)
        )

    data = resp.json()
    content_blocks = data.get("content", [])
    text_parts: List[str] = []
    for block in content_blocks:
        if isinstance(block, dict) and (block.get("type") == "text" or "text" in block):
            t = block.get("text")
            if isinstance(t, str):
                text_parts.append(t)
    text = "".join(text_parts)

    usage = data.get("usage", {})
    tokens_in = int(usage.get("input_tokens", 0))
    tokens_out = int(usage.get("output_tokens", 0))

    if data.get("stop_reason") == "max_tokens":
        raise LLMTruncatedError(
            redact_secrets(f"Anthropic response truncated (max_tokens) for model {model}", secrets),
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            model=model,
            partial_text=text,
        )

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
    url_base = base_url or (
        os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1")
        if api_key is None
        else "https://api.openai.com/v1"
    )
    parsed_host = (urlparse(url_base).hostname or "").lower().rstrip(".")
    if is_builtin_catalog_url(url_base) and parsed_host == "api.anthropic.com":
        return _call_anthropic_rest(
            model=model,
            messages=messages,
            temperature=temperature,
            timeout_s=timeout_s,
            expect_json=expect_json,
            base_url=url_base,
            api_key=api_key,
            max_tokens=max_tokens,
        )

    is_custom = not is_builtin_catalog_url(url_base)
    if is_custom:
        url_base = validate_custom_base_url(url_base)

    load_project_env()
    url = f"{url_base.rstrip('/')}/chat/completions"
    key = os.getenv("OPENAI_API_KEY", "") if api_key is None else api_key
    secrets = (key,) if key else ()

    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"

    payload: Dict[str, Any] = {
        "model": model,
        "messages": messages,
    }
    if not _is_openai_no_temp_model(model):
        payload["temperature"] = temperature
    if max_tokens is not None:
        token_key = "max_completion_tokens" if _is_openai_reasoning_model(model) else "max_tokens"
        payload[token_key] = int(max_tokens)
    if expect_json:
        payload["response_format"] = {"type": "json_object"}

    post_kwargs: Dict[str, Any] = {"json": payload, "headers": headers, "timeout": timeout_s}
    if is_custom:
        post_kwargs["allow_redirects"] = False
    try:
        resp = requests.post(url, **post_kwargs)
    except (requests.Timeout, requests.ConnectionError) as e:
        raise RetryableLLMError(
            redact_secrets(f"OpenAI-compat connection/timeout error: {e}", secrets)
        ) from None

    if is_custom and 300 <= getattr(resp, "status_code", 0) < 400:
        raise UnsafeURLError("Redirects are not allowed for custom provider URLs.")

    # Fallback once if provider rejects response_format
    if (
        resp.status_code == 400
        and "response_format" in payload
        and "response_format" in (getattr(resp, "text", "") or "").lower()
    ):
        payload_no_rf = dict(payload)
        payload_no_rf.pop("response_format", None)
        retry_kwargs: Dict[str, Any] = {"json": payload_no_rf, "headers": headers, "timeout": timeout_s}
        if is_custom:
            retry_kwargs["allow_redirects"] = False
        try:
            resp = requests.post(url, **retry_kwargs)
        except (requests.Timeout, requests.ConnectionError) as e:
            raise RetryableLLMError(
                redact_secrets(f"OpenAI-compat connection/timeout error: {e}", secrets)
            ) from None
        if is_custom and 300 <= getattr(resp, "status_code", 0) < 400:
            raise UnsafeURLError("Redirects are not allowed for custom provider URLs.")

    if resp.status_code == 429:
        _raise_rate_limit_error("OpenAI-compat", resp, model=model, secrets=secrets)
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

    choice0 = choices[0]
    text = choice0.get("message", {}).get("content", "") or ""
    usage = data.get("usage", {})
    tokens_in = int(usage.get("prompt_tokens", 0))
    tokens_out = int(usage.get("completion_tokens", 0))

    if choice0.get("finish_reason") == "length":
        raise LLMTruncatedError(
            redact_secrets(f"OpenAI-compat response truncated (length) for model {model}", secrets),
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            model=model,
            partial_text=text,
        )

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
            thinking_level=kwargs.get("thinking_level"),
        )
    elif provider_clean in ("anthropic", "claude"):
        return _call_anthropic_rest(
            model=model,
            messages=messages,
            temperature=temperature,
            timeout_s=timeout_s,
            expect_json=expect_json,
            base_url=kwargs.get("base_url"),
            api_key=kwargs.get("api_key"),
            max_tokens=kwargs.get("max_tokens"),
        )
    elif provider_clean in ("openai_compat", "openai", "deepseek", "groq", "custom"):
        resolved_base_url = kwargs.get("base_url") or _OPENAI_COMPAT_DEFAULT_URLS.get(provider_clean)
        return _call_openai_compat_rest(
            model=model,
            messages=messages,
            temperature=temperature,
            timeout_s=timeout_s,
            expect_json=expect_json,
            base_url=resolved_base_url,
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
