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
    LLMQuotaExhaustedError,
    LLMRateLimitError,
    LLMTruncatedError,
    RetryableLLMError,
    execute_provider_call,
    format_reset_ist,
    redact_secrets,
)

_DEFAULT_EXECUTE_PROVIDER_CALL = execute_provider_call
DEFAULT_RATE_LIMIT_RETRY_S = 2.0
MAX_RATE_LIMIT_RETRY_S = 60.0
SHORTER_ANSWER_INSTRUCTION = (
    "Important: your previous response was cut off at the token limit. "
    "Keep the output concise and complete."
)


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

    def _build_concise_retry_messages(orig_messages: List[Dict[str, str]]) -> List[Dict[str, str]]:
        copied = [dict(m) for m in orig_messages]
        if copied and copied[-1].get("role") == "user":
            prev_content = str(copied[-1].get("content", ""))
            copied[-1]["content"] = (
                f"{prev_content}\n\n{SHORTER_ANSWER_INSTRUCTION}"
                if prev_content
                else SHORTER_ANSWER_INSTRUCTION
            )
        else:
            copied.append({"role": "user", "content": SHORTER_ANSWER_INSTRUCTION})
        return copied

    def _default_key_env_for_provider(tier_provider: str, extras: Dict[str, Any]) -> Optional[str]:
        p = (tier_provider or "").strip().lower()
        if p == "gemini":
            return "GEMINI_API_KEY"
        if p in ("anthropic", "claude"):
            return "ANTHROPIC_API_KEY"
        if p == "openai":
            return "OPENAI_API_KEY"
        if p == "deepseek":
            return "DEEPSEEK_API_KEY"
        if p == "groq":
            return "GROQ_API_KEY"
        if p == "openai_compat":
            base_url_l = str(extras.get("base_url", "")).lower()
            if "anthropic" in base_url_l:
                return "ANTHROPIC_API_KEY"
            if "deepseek" in base_url_l:
                return "DEEPSEEK_API_KEY"
            if "groq" in base_url_l:
                return "GROQ_API_KEY"
            return "OPENAI_API_KEY"
        return None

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
            return kw

        default_env = _default_key_env_for_provider(tier_provider, kw)
        if default_env:
            val = resolve_api_key(default_env, user_id=user_id, db_path=db_path)
            if not val and not is_mocked_provider:
                if tier_provider.lower() in ("gemini", "anthropic", "claude") or user_id != "local":
                    raise LLMError(
                        f"API key '{default_env}' is missing. Configure it in AI Settings or .env"
                    )
            if val:
                _remember_secret(val)
                kw["api_key"] = val
        elif user_id != "local" and tier_provider.lower() != "fake":
            kw["api_key"] = ""
        return kw

    def _sleep(seconds: float) -> None:
        if sleep_fn is not None:
            sleep_fn(seconds)
        else:
            time.sleep(seconds)

    def _log_failure(
        *,
        prov: str,
        mod: str,
        tok_in: int = 0,
        tok_out: int = 0,
        cost: Optional[float] = 0.0,
        lat_ms: int,
        is_backup: bool,
        err_text: str,
    ) -> None:
        log_llm_call(
            agent=agent,
            provider=prov,
            model=mod,
            tokens_in=tok_in,
            tokens_out=tok_out,
            cost_usd=cost,
            latency_ms=lat_ms,
            success=False,
            backup_used=is_backup,
            run_id=run_id,
            error=redact_secrets(err_text, known_secrets),
            db_path=db_path,
            user_id=user_id,
        )

    def _pick_earliest_quota_error(errors: List[LLMRateLimitError]) -> LLMRateLimitError:
        def _sort_key(item: LLMRateLimitError) -> tuple[int, str]:
            if item.reset_at_utc:
                return (0, str(item.reset_at_utc))
            return (1, "")

        return min(errors, key=_sort_key)

    extra_kwargs = {**cfg_extras, **override_extras}
    start_time = time.perf_counter()
    backup_used = False
    current_provider = provider
    current_model = model
    current_temp = temperature
    current_timeout = timeout_s
    has_backup = bool(backup_model and (backup_model != model or backup_provider != provider))

    raw_text = ""
    tokens_in = 0
    tokens_out = 0
    parsed_data = None
    last_error: Optional[Exception] = None
    primary_hit_quota_pause = False
    quota_errors: List[LLMRateLimitError] = []
    last_tier_logged_failure = False

    # Step 1: Attempt execution with primary, then fallback to backup on failure
    max_retries_per_tier = 2
    executed = False

    for tier in ("primary", "backup"):
        if tier == "backup":
            if not has_backup:
                break
            backup_used = True
            current_provider = backup_provider
            current_model = backup_model
            current_temp = backup_temperature
            current_timeout = backup_timeout_s
            extra_kwargs = {**backup_extras, **override_extras}

        last_tier_logged_failure = False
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
            attempt_start = time.perf_counter()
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
            except LLMTruncatedError as trunc_err:
                trunc_lat_ms = int((time.perf_counter() - attempt_start) * 1000)
                trunc_cost = calculate_cost_usd(current_model, trunc_err.tokens_in, trunc_err.tokens_out)
                safe_trunc_msg = redact_secrets(str(trunc_err), known_secrets)
                _log_failure(
                    prov=current_provider,
                    mod=current_model,
                    tok_in=trunc_err.tokens_in,
                    tok_out=trunc_err.tokens_out,
                    cost=trunc_cost,
                    lat_ms=trunc_lat_ms,
                    is_backup=backup_used,
                    err_text=f"Truncated at token limit: {safe_trunc_msg}",
                )
                # Retry ONCE from ORIGINAL prompt asking for a shorter answer (no broken partial JSON!)
                concise_messages = _build_concise_retry_messages(messages)
                retry_start = time.perf_counter()
                try:
                    raw_text, tokens_in, tokens_out = execute_provider_call(
                        provider=current_provider,
                        model=current_model,
                        agent=agent,
                        messages=concise_messages,
                        temperature=current_temp,
                        timeout_s=current_timeout,
                        expect_json=expect_json,
                        **tier_kwargs,
                    )
                    executed = True
                    break
                except LLMTruncatedError as trunc_err2:
                    retry_lat_ms = int((time.perf_counter() - retry_start) * 1000)
                    retry_cost = calculate_cost_usd(current_model, trunc_err2.tokens_in, trunc_err2.tokens_out)
                    safe_trunc2 = redact_secrets(str(trunc_err2), known_secrets)
                    _log_failure(
                        prov=current_provider,
                        mod=current_model,
                        tok_in=trunc_err2.tokens_in,
                        tok_out=trunc_err2.tokens_out,
                        cost=retry_cost,
                        lat_ms=retry_lat_ms,
                        is_backup=backup_used,
                        err_text=f"Truncated after concise retry: {safe_trunc2}",
                    )
                    raise LLMError(
                        redact_secrets(
                            f"LLM response truncated at token limit after concise retry for agent '{agent}': {safe_trunc2}",
                            known_secrets,
                        )
                    ) from None
                except LLMRateLimitError as rl_err:
                    retry_lat_ms = int((time.perf_counter() - retry_start) * 1000)
                    safe_rl = redact_secrets(str(rl_err), known_secrets)
                    _log_failure(
                        prov=current_provider,
                        mod=current_model,
                        lat_ms=retry_lat_ms,
                        is_backup=backup_used,
                        err_text=safe_rl,
                    )
                    is_rl_long_or_daily = bool(
                        rl_err.is_daily_quota
                        or (rl_err.retry_after_s is not None and rl_err.retry_after_s > MAX_RATE_LIMIT_RETRY_S)
                    )
                    if is_rl_long_or_daily:
                        r_utc, r_ist = rl_err.reset_at_utc, rl_err.reset_ist
                        if not r_utc or not r_ist:
                            r_utc, r_ist = format_reset_ist(rl_err.retry_after_s)
                        raise LLMQuotaExhaustedError(
                            safe_rl,
                            retry_after_s=rl_err.retry_after_s,
                            is_daily_quota=rl_err.is_daily_quota,
                            reset_at_utc=r_utc,
                            reset_ist=r_ist,
                            model=rl_err.model or current_model,
                        ) from None
                    raise LLMError(
                        redact_secrets(
                            f"Concise retry failed after truncation for agent '{agent}': {safe_rl}",
                            known_secrets,
                        )
                    ) from None
                except Exception as retry_err:
                    retry_lat_ms = int((time.perf_counter() - retry_start) * 1000)
                    safe_retry_err = redact_secrets(str(retry_err), known_secrets)
                    _log_failure(
                        prov=current_provider,
                        mod=current_model,
                        lat_ms=retry_lat_ms,
                        is_backup=backup_used,
                        err_text=f"Concise retry failed after truncation: {safe_retry_err}",
                    )
                    raise LLMError(
                        redact_secrets(
                            f"Concise retry failed after truncation for agent '{agent}': {safe_retry_err}",
                            known_secrets,
                        )
                    ) from None
            except LLMRateLimitError as e:
                is_long_or_daily = bool(
                    e.is_daily_quota
                    or (e.retry_after_s is not None and e.retry_after_s > MAX_RATE_LIMIT_RETRY_S)
                )
                r_utc = e.reset_at_utc
                r_ist = e.reset_ist
                if is_long_or_daily and (not r_utc or not r_ist):
                    r_utc, r_ist = format_reset_ist(e.retry_after_s)
                safe_err = LLMRateLimitError(
                    redact_secrets(str(e), known_secrets),
                    retry_after_s=e.retry_after_s,
                    is_daily_quota=e.is_daily_quota,
                    reset_at_utc=r_utc,
                    reset_ist=r_ist,
                    model=e.model or current_model,
                )
                last_error = safe_err

                # Daily quota / long-wait 429 (or backup hitting any 429 after primary quota pause):
                # Do NOT sleep or retry this model — log immediately and fail over!
                if is_long_or_daily or (tier == "backup" and primary_hit_quota_pause):
                    if tier == "primary" and is_long_or_daily:
                        primary_hit_quota_pause = True
                    quota_errors.append(safe_err)
                    _log_failure(
                        prov=current_provider,
                        mod=current_model,
                        lat_ms=int((time.perf_counter() - attempt_start) * 1000),
                        is_backup=backup_used,
                        err_text=str(safe_err),
                    )
                    last_tier_logged_failure = True
                    break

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
        if not last_tier_logged_failure:
            _log_failure(
                prov=current_provider,
                mod=current_model,
                lat_ms=latency_ms,
                is_backup=backup_used,
                err_text=err_msg,
            )

        if primary_hit_quota_pause and (not has_backup or isinstance(last_error, LLMRateLimitError)):
            chosen = _pick_earliest_quota_error(quota_errors) if quota_errors else None
            r_utc = chosen.reset_at_utc if chosen else None
            r_ist = chosen.reset_ist if chosen else None
            r_delay = chosen.retry_after_s if chosen else None
            r_daily = chosen.is_daily_quota if chosen else False
            r_model = chosen.model if chosen else current_model
            if not r_utc or not r_ist:
                r_utc, r_ist = format_reset_ist(r_delay)
            raise LLMQuotaExhaustedError(
                redact_secrets(
                    f"LLM quota exhausted for agent '{agent}' (resets at {r_ist}): {err_msg}",
                    known_secrets,
                ),
                retry_after_s=r_delay,
                is_daily_quota=r_daily,
                reset_at_utc=r_utc,
                reset_ist=r_ist,
                model=r_model,
            ) from None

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
            except LLMTruncatedError as trunc_rep_err:
                tokens_in += trunc_rep_err.tokens_in
                tokens_out += trunc_rep_err.tokens_out
                latency_ms = int((time.perf_counter() - start_time) * 1000)
                cost_usd = calculate_cost_usd(current_model, tokens_in, tokens_out)
                safe_rep_err = redact_secrets(str(trunc_rep_err), known_secrets)
                _log_failure(
                    prov=current_provider,
                    mod=current_model,
                    tok_in=tokens_in,
                    tok_out=tokens_out,
                    cost=cost_usd,
                    lat_ms=latency_ms,
                    is_backup=backup_used,
                    err_text=f"JSON repair truncated at token limit: {safe_rep_err}",
                )
                raise LLMError(
                    redact_secrets(
                        f"JSON validation failed after repair retry (truncated): {safe_rep_err}",
                        known_secrets,
                    )
                ) from None
            except LLMRateLimitError as rl_rep_err:
                latency_ms = int((time.perf_counter() - start_time) * 1000)
                cost_usd = calculate_cost_usd(current_model, tokens_in, tokens_out)
                safe_rep_err = redact_secrets(str(rl_rep_err), known_secrets)
                _log_failure(
                    prov=current_provider,
                    mod=current_model,
                    tok_in=tokens_in,
                    tok_out=tokens_out,
                    cost=cost_usd,
                    lat_ms=latency_ms,
                    is_backup=backup_used,
                    err_text=f"JSON repair rate limited: {safe_rep_err}",
                )
                is_rep_long = bool(
                    rl_rep_err.is_daily_quota
                    or (rl_rep_err.retry_after_s is not None and rl_rep_err.retry_after_s > MAX_RATE_LIMIT_RETRY_S)
                )
                if is_rep_long:
                    r_utc, r_ist = rl_rep_err.reset_at_utc, rl_rep_err.reset_ist
                    if not r_utc or not r_ist:
                        r_utc, r_ist = format_reset_ist(rl_rep_err.retry_after_s)
                    raise LLMQuotaExhaustedError(
                        safe_rep_err,
                        retry_after_s=rl_rep_err.retry_after_s,
                        is_daily_quota=rl_rep_err.is_daily_quota,
                        reset_at_utc=r_utc,
                        reset_ist=r_ist,
                        model=rl_rep_err.model or current_model,
                    ) from None
                raise LLMError(
                    redact_secrets(
                        f"JSON validation failed after repair retry: {safe_rep_err}",
                        known_secrets,
                    )
                ) from None
            except Exception as final_err:
                latency_ms = int((time.perf_counter() - start_time) * 1000)
                cost_usd = calculate_cost_usd(current_model, tokens_in, tokens_out)
                safe_final_err = redact_secrets(str(final_err), known_secrets)
                _log_failure(
                    prov=current_provider,
                    mod=current_model,
                    tok_in=tokens_in,
                    tok_out=tokens_out,
                    cost=cost_usd,
                    lat_ms=latency_ms,
                    is_backup=backup_used,
                    err_text=f"JSON validation failed after repair: {safe_final_err}",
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
