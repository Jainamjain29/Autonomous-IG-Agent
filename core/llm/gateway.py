"""Unified AI model gateway for multi-agent execution."""
from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Union

import yaml

from core.llm.db import log_llm_call
from core.llm.pricing import calculate_cost_usd
from core.llm.providers import (
    LLMError,
    LLMRateLimitError,
    RetryableLLMError,
    execute_provider_call,
    redact_secrets,
)

_DEFAULT_EXECUTE_PROVIDER_CALL = execute_provider_call
DEFAULT_RATE_LIMIT_RETRY_S = 2.0
MAX_RATE_LIMIT_RETRY_S = 60.0


@dataclass
class LLMResponse:
    """Standardized response from the LLM model gateway."""
    text: str
    data: Any
    provider: str
    model: str
    tokens_in: int
    tokens_out: int
    cost_usd: Optional[float]
    latency_ms: int
    backup_used: bool = False


_AGENTS_CONFIG_CACHE: Optional[Dict[str, Any]] = None


def load_agent_config(config_path: Union[str, Path] = "config/agents.yaml") -> Dict[str, Any]:
    """Load agents.yaml configuration."""
    global _AGENTS_CONFIG_CACHE
    if _AGENTS_CONFIG_CACHE is not None:
        return _AGENTS_CONFIG_CACHE

    path = Path(config_path)
    if not path.is_absolute() and not path.exists():
        project_root = Path(__file__).resolve().parent.parent.parent
        candidate = project_root / config_path
        if candidate.exists():
            path = candidate

    if not path.exists():
        _AGENTS_CONFIG_CACHE = {
            "defaults": {
                "provider": "gemini",
                "model": "gemini-2.5-flash",
                "temperature": 0.7,
                "timeout_s": 30,
                "backup": {
                    "provider": "gemini",
                    "model": "gemini-2.5-flash-lite",
                    "temperature": 0.7,
                    "timeout_s": 30,
                },
            },
            "agents": {},
        }
        return _AGENTS_CONFIG_CACHE

    with open(path, "r", encoding="utf-8") as f:
        _AGENTS_CONFIG_CACHE = yaml.safe_load(f) or {}
    return _AGENTS_CONFIG_CACHE


def _extract_and_parse_json(raw_text: str) -> Any:
    """Parse JSON string, stripping markdown code fences or conversational text if present."""
    text = raw_text.strip()

    # 1. Direct parse attempt
    try:
        return json.loads(text)
    except Exception:
        pass

    # 2. Extract content from code fences ```json ... ``` or ``` ... ``` anywhere in text
    fence_match = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", text, re.IGNORECASE)
    if fence_match:
        fenced_content = fence_match.group(1).strip()
        try:
            return json.loads(fenced_content)
        except Exception:
            pass

    # 3. Strip leading/trailing code fences if present at boundaries
    stripped = re.sub(r"^```[a-zA-Z]*\s*", "", text)
    stripped = re.sub(r"\s*```$", "", stripped).strip()
    try:
        return json.loads(stripped)
    except Exception:
        pass

    # 4. Search for the outermost JSON object {...} or array [...]
    start_obj = text.find("{")
    start_arr = text.find("[")

    if start_obj != -1 and (start_arr == -1 or start_obj < start_arr):
        end_idx = text.rfind("}")
        if end_idx != -1 and end_idx > start_obj:
            try:
                return json.loads(text[start_obj : end_idx + 1])
            except Exception:
                pass
    elif start_arr != -1:
        end_idx = text.rfind("]")
        if end_idx != -1 and end_idx > start_arr:
            try:
                return json.loads(text[start_arr : end_idx + 1])
            except Exception:
                pass

    # 5. Regex search fallback
    match = re.search(r"(\{[\s\S]*\}|\[[\s\S]*\])", text)
    if match:
        return json.loads(match.group(1))

    raise json.JSONDecodeError("Could not find valid JSON in response", text, 0)


def _validate_json_schema(parsed_data: Any, schema: Dict[str, Any]) -> None:
    """Validate parsed JSON against expected required schema fields."""
    if not isinstance(parsed_data, dict):
        if schema.get("type") == "object" or "required" in schema:
            raise ValueError(f"Expected JSON object, got {type(parsed_data).__name__}")
        return

    required = schema.get("required", [])
    missing = [req for req in required if req not in parsed_data]
    if missing:
        raise ValueError(f"Missing required schema fields: {missing}")


def complete(
    agent: str,
    messages: List[Dict[str, str]],
    *,
    json_schema: Optional[Dict[str, Any]] = None,
    run_id: Optional[str] = None,
    db_path: Optional[Union[str, Path]] = None,
    user_id: str = "local",
    sleep_fn: Optional[Callable[[float], None]] = None,
    **overrides: Any,
) -> LLMResponse:
    """Execute LLM call for a specific agent with retries, backup switching, and usage logging.
    
    Args:
        agent: Name of the agent making the call (e.g. 'content', 'qc', 'video_gen')
        messages: List of chat messages [{'role': 'user', 'content': '...'}]
        json_schema: Optional JSON schema specifying structure and required keys
        run_id: Optional execution run identifier for usage tracking
        db_path: Optional override for core database path
        user_id: User identifier for multi-tenant settings and audit (default 'local')
        sleep_fn: Optional sleep callable used for retry backoff (defaults to time.sleep)
        **overrides: Override configuration (provider, model, temperature, timeout_s, backup)
    """
    from core.settings.service import get_effective_config, resolve_api_key

    eff_cfg = get_effective_config(agent, user_id=user_id, db_path=db_path)

    # Resolve primary configuration
    provider = overrides.get("provider", eff_cfg.get("provider", "gemini"))
    model = overrides.get("model", eff_cfg.get("model", "gemini-2.5-flash"))
    temperature = overrides.get("temperature", eff_cfg.get("temperature", 0.7))
    timeout_s = overrides.get("timeout_s", eff_cfg.get("timeout_s", 30))

    # Resolve backup configuration
    eff_backup = eff_cfg.get("backup", {})
    backup_cfg = overrides.get("backup", eff_backup)
    backup_provider = backup_cfg.get("provider", provider)
    backup_model = backup_cfg.get("model", "gemini-2.5-flash-lite")
    backup_temperature = backup_cfg.get("temperature", temperature)
    backup_timeout_s = backup_cfg.get("timeout_s", timeout_s)

    expect_json = json_schema is not None

    # Resolve extra config parameters (base_url, max_tokens, api_key_env, etc.)
    _non_llm_keys = (
        "provider", "model", "temperature", "timeout_s", "backup", "sources",
        "video_engine", "google_video_model", "google_video_resolution",
        "google_video_cost_per_second_usd", "google_video_max_clips", "google_video_cost_cap_usd",
    )
    cfg_extras = {k: v for k, v in eff_cfg.items() if k not in _non_llm_keys}
    override_extras = {k: v for k, v in overrides.items() if k not in _non_llm_keys}
    backup_extras = {k: v for k, v in backup_cfg.items() if k not in _non_llm_keys}

    is_mocked_provider = execute_provider_call is not _DEFAULT_EXECUTE_PROVIDER_CALL
    known_secrets: List[str] = []

    def _remember_secret(val: Any) -> None:
        if val:
            s = str(val)
            if s and s not in known_secrets:
                known_secrets.append(s)

    def _resolve_tier_keys(tier_provider: str, extras: Dict[str, Any]) -> Dict[str, Any]:
        kw = dict(extras)
        if "api_key" in kw:
            _remember_secret(kw["api_key"])
            return kw
        if "api_key_env" in kw:
            env_var = kw.pop("api_key_env")
            val = resolve_api_key(env_var, user_id=user_id, db_path=db_path)
            if not val and tier_provider != "fake" and not is_mocked_provider:
                raise LLMError(f"API key '{env_var}' is missing. Configure it in AI Settings or .env")
            if val:
                _remember_secret(val)
                kw["api_key"] = val
        elif tier_provider == "gemini":
            val = resolve_api_key("GEMINI_API_KEY", user_id=user_id, db_path=db_path)
            if not val and not is_mocked_provider:
                raise LLMError("API key 'GEMINI_API_KEY' is missing. Configure it in AI Settings or .env")
            if val:
                _remember_secret(val)
                kw["api_key"] = val
        elif tier_provider == "openai_compat":
            default_env = "ANTHROPIC_API_KEY" if ("anthropic" in str(kw.get("base_url", "")).lower()) else "OPENAI_API_KEY"
            val = resolve_api_key(default_env, user_id=user_id, db_path=db_path)
            if val:
                _remember_secret(val)
                kw["api_key"] = val
        return kw

    def _sleep(seconds: float) -> None:
        if sleep_fn is not None:
            sleep_fn(seconds)
        else:
            time.sleep(seconds)

    extra_kwargs = {**cfg_extras, **override_extras}
    start_time = time.perf_counter()
    backup_used = False
    current_provider = provider
    current_model = model
    current_temp = temperature
    current_timeout = timeout_s

    raw_text = ""
    tokens_in = 0
    tokens_out = 0
    parsed_data = None
    last_error: Optional[Exception] = None

    # Step 1: Attempt execution with primary, then fallback to backup on failure
    max_retries_per_tier = 2
    executed = False

    for tier in ("primary", "backup"):
        if tier == "backup":
            if not backup_model or (backup_model == model and backup_provider == provider):
                break
            backup_used = True
            current_provider = backup_provider
            current_model = backup_model
            current_temp = backup_temperature
            current_timeout = backup_timeout_s
            extra_kwargs = {**backup_extras, **override_extras}

        try:
            tier_kwargs = _resolve_tier_keys(current_provider, extra_kwargs)
        except LLMError as key_err:
            safe_key_err = LLMError(redact_secrets(str(key_err), known_secrets))
            if last_error is None:
                last_error = safe_key_err
            else:
                last_error = LLMError(redact_secrets(f"{last_error}; {safe_key_err}", known_secrets))
            continue

        rate_limit_retried = False
        for attempt in range(max_retries_per_tier + 1):
            try:
                raw_text, tokens_in, tokens_out = execute_provider_call(
                    provider=current_provider,
                    model=current_model,
                    agent=agent,
                    messages=messages,
                    temperature=current_temp,
                    timeout_s=current_timeout,
                    expect_json=expect_json,
                    **tier_kwargs,
                )
                executed = True
                break
            except LLMRateLimitError as e:
                last_error = LLMRateLimitError(
                    redact_secrets(str(e), known_secrets),
                    retry_after_s=e.retry_after_s,
                )
                if not rate_limit_retried and attempt < max_retries_per_tier:
                    rate_limit_retried = True
                    raw_delay = e.retry_after_s
                    if raw_delay is None:
                        delay_s = DEFAULT_RATE_LIMIT_RETRY_S
                    else:
                        delay_s = min(max(float(raw_delay), 0.0), MAX_RATE_LIMIT_RETRY_S)
                    _sleep(delay_s)
                    continue
                break
            except RetryableLLMError as e:
                last_error = RetryableLLMError(redact_secrets(str(e), known_secrets))
                if rate_limit_retried:
                    break
                if attempt < max_retries_per_tier:
                    _sleep(0.2 * (2 ** attempt))
                    continue
                break
            except Exception as e:
                last_error = LLMError(redact_secrets(str(e), known_secrets))
                break

        if executed:
            break

    if not executed:
        latency_ms = int((time.perf_counter() - start_time) * 1000)
        err_msg = redact_secrets(
            str(last_error) if last_error else "LLM execution failed",
            known_secrets,
        )
        log_llm_call(
            agent=agent,
            provider=current_provider,
            model=current_model,
            tokens_in=0,
            tokens_out=0,
            cost_usd=0.0,
            latency_ms=latency_ms,
            success=False,
            backup_used=backup_used,
            run_id=run_id,
            error=err_msg,
            db_path=db_path,
            user_id=user_id,
        )
        raise LLMError(
            redact_secrets(
                f"LLM call failed for agent '{agent}' on both primary and backup: {err_msg}",
                known_secrets,
            )
        ) from None

    # Step 2: Validate JSON schema and handle one repair retry if needed
    if expect_json and json_schema is not None:
        try:
            parsed_data = _extract_and_parse_json(raw_text)
            _validate_json_schema(parsed_data, json_schema)
        except Exception as parse_err:
            # One repair retry
            repair_prompt = (
                f"The previous output was invalid JSON or missing required fields: {parse_err}\n"
                f"Required schema: {json.dumps(json_schema)}\n"
                f"Please fix and output ONLY valid JSON without explanation:\n{raw_text}"
            )
            repair_messages = list(messages) + [
                {"role": "assistant", "content": raw_text},
                {"role": "user", "content": repair_prompt},
            ]
            try:
                repaired_text, rep_in, rep_out = execute_provider_call(
                    provider=current_provider,
                    model=current_model,
                    agent=agent,
                    messages=repair_messages,
                    temperature=0.1,
                    timeout_s=current_timeout,
                    expect_json=True,
                    **tier_kwargs,
                )
                tokens_in += rep_in
                tokens_out += rep_out
                parsed_data = _extract_and_parse_json(repaired_text)
                _validate_json_schema(parsed_data, json_schema)
                raw_text = repaired_text
            except Exception as final_err:
                latency_ms = int((time.perf_counter() - start_time) * 1000)
                cost_usd = calculate_cost_usd(current_model, tokens_in, tokens_out)
                safe_final_err = redact_secrets(str(final_err), known_secrets)
                log_llm_call(
                    agent=agent,
                    provider=current_provider,
                    model=current_model,
                    tokens_in=tokens_in,
                    tokens_out=tokens_out,
                    cost_usd=cost_usd,
                    latency_ms=latency_ms,
                    success=False,
                    backup_used=backup_used,
                    run_id=run_id,
                    error=f"JSON validation failed after repair: {safe_final_err}",
                    db_path=db_path,
                    user_id=user_id,
                )
                raise LLMError(
                    redact_secrets(
                        f"JSON validation failed after repair retry: {safe_final_err}",
                        known_secrets,
                    )
                ) from None

    # Step 3: Record successful usage log
    latency_ms = int((time.perf_counter() - start_time) * 1000)
    cost_usd = calculate_cost_usd(current_model, tokens_in, tokens_out)

    log_llm_call(
        agent=agent,
        provider=current_provider,
        model=current_model,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        cost_usd=cost_usd,
        latency_ms=latency_ms,
        success=True,
        backup_used=backup_used,
        run_id=run_id,
        error=None,
        db_path=db_path,
        user_id=user_id,
    )

    return LLMResponse(
        text=raw_text,
        data=parsed_data,
        provider=current_provider,
        model=current_model,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        cost_usd=cost_usd,
        latency_ms=latency_ms,
        backup_used=backup_used,
    )
