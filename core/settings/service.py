"""High-level service interface for managing agent configurations, API keys, and testing connections."""
from __future__ import annotations

import math
import os
import re
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple, Union

from core.settings import crypto, store


VALID_AGENTS: Set[str] = {
    "content",
    "video_gen",
    "sync_merge",
    "qc",
    "posting",
    "insight",
}

VALID_PROVIDERS: Set[str] = {"gemini", "openai_compat", "fake"}

OPENAI_COMPAT_PRESETS: Dict[str, str] = {
    "OpenAI": "https://api.openai.com/v1",
    "Anthropic": "https://api.anthropic.com/v1/",
    "DeepSeek": "https://api.deepseek.com/v1",
    "Groq": "https://api.groq.com/openai/v1",
    "OpenRouter": "https://openrouter.ai/api/v1",
    "Ollama (local)": "http://localhost:11434/v1",
}

VALID_VIDEO_ENGINES: Set[str] = {"ai_code", "google_video", "placeholder"}
VIDEO_ENGINE_ALIASES: Dict[str, str] = {"claude_code": "ai_code", "veo": "google_video"}
DEFAULT_VIDEO_ENGINE: str = "ai_code"
# Google deprecated gemini-omni-1.1-flash and routes it to gemini-omni-1.2-flash
# (https://ai.google.dev/gemini-api/docs/omni).
DEFAULT_GOOGLE_VIDEO_MODEL: str = "gemini-omni-1.2-flash"
DEFAULT_GOOGLE_VIDEO_RESOLUTION: str = "720p"
VALID_GOOGLE_VIDEO_RESOLUTIONS: Set[str] = {"360p", "720p", "1080p", "4k"}
DEFAULT_GOOGLE_VIDEO_COST_PER_SECOND_USD: float = 0.07
DEFAULT_GOOGLE_VIDEO_MAX_CLIPS: int = 8
DEFAULT_GOOGLE_VIDEO_COST_CAP_USD: float = 5.0

_VIDEO_ENGINE_FIELDS: Set[str] = {
    "video_engine",
    "google_video_model",
    "google_video_resolution",
    "google_video_cost_per_second_usd",
    "google_video_max_clips",
    "google_video_cost_cap_usd",
}

VALID_THINKING_LEVELS: Set[str] = {"minimal", "low", "medium", "high", "xhigh"}

NON_SECRET_FIELDS: Set[str] = {
    "provider",
    "model",
    "base_url",
    "api_key_env",
    "temperature",
    "timeout_s",
    "max_tokens",
    "thinking_level",
    "video_engine",
    "google_video_model",
    "google_video_resolution",
    "google_video_cost_per_second_usd",
    "google_video_max_clips",
    "google_video_cost_cap_usd",
}


def _get_yaml_config(config_path: Union[str, Path] = "config/agents.yaml") -> Dict[str, Any]:
    from core.llm.gateway import load_agent_config
    return load_agent_config(config_path)


def get_effective_config(
    agent: str,
    user_id: str = "local",
    config_path: Union[str, Path] = "config/agents.yaml",
    db_path: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    """Resolve effective configuration combining yaml defaults and saved user overrides.
    
    Returns a dict containing the resolved configuration values, with a nested 'sources'
    dict detailing whether each field originates from 'saved' or 'default'.
    """
    yaml_config = _get_yaml_config(config_path)
    defaults = dict(yaml_config.get("defaults", {}))
    defaults_backup = dict(defaults.pop("backup", {}))

    agent_yaml = dict(yaml_config.get("agents", {}).get(agent, {}))
    agent_backup = dict(agent_yaml.pop("backup", {}))

    # Baseline YAML config for agent
    baseline = {**defaults, **agent_yaml}
    baseline_backup = {**defaults_backup, **agent_backup}

    # Saved overrides from SQLite
    saved = store.get_agent_settings(agent, user_id, db_path) or {}
    saved_backup = dict(saved.get("backup", {}))

    effective: Dict[str, Any] = {}
    sources: Dict[str, Any] = {}

    # Merge primary tier
    all_keys = set(baseline.keys()).union(set(k for k in saved.keys() if k != "backup"))
    for k in all_keys:
        if k in saved and saved[k] is not None:
            effective[k] = saved[k]
            sources[k] = "saved"
        elif k in baseline:
            effective[k] = baseline[k]
            sources[k] = "default"

    # Merge backup tier
    effective_backup: Dict[str, Any] = {}
    sources_backup: Dict[str, Any] = {}
    all_backup_keys = set(baseline_backup.keys()).union(set(saved_backup.keys()))

    for k in all_backup_keys:
        if k in saved_backup and saved_backup[k] is not None:
            effective_backup[k] = saved_backup[k]
            sources_backup[k] = "saved"
        elif k in baseline_backup:
            effective_backup[k] = baseline_backup[k]
            sources_backup[k] = "default"

    effective["backup"] = effective_backup
    sources["backup"] = sources_backup
    effective["sources"] = sources

    return effective


def resolve_api_key(
    key_name: str,
    user_id: str = "local",
    db_path: Optional[Union[str, Path]] = None,
) -> Optional[str]:
    """Resolve an API key's plaintext value.

    Checks the requested user_id's encrypted DB record first.
    Falls back to .env / environment variables ONLY when user_id == "local".
    For any other user_id, returns None if no key is saved for that user.
    """
    # 1. Check encrypted database store for this specific user
    record = store.get_api_key_record(key_name, user_id, db_path)
    if record is not None:
        try:
            return crypto.decrypt(record["ciphertext"])
        except Exception:
            if user_id != "local":
                return None

    # 2. Fall back to environment variable (.env) ONLY for local single-user mode
    if user_id == "local":
        from core.env import load_project_env
        load_project_env()
        env_val = os.getenv(key_name)
        if env_val and env_val.strip():
            return env_val.strip()

    return None


def get_api_key_status(
    key_name: str,
    user_id: str = "local",
    db_path: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    """Return the status ('saved', 'env', 'missing') and last4 digits of an API key.

    source/status 'env' is ONLY possible when user_id == "local".
    """
    record = store.get_api_key_record(key_name, user_id, db_path)
    if record is not None:
        return {"status": "saved", "last4": record["last4"], "updated_at": record["updated_at"]}

    if user_id == "local":
        from core.env import load_project_env
        load_project_env()
        env_val = os.getenv(key_name)
        if env_val and env_val.strip():
            stripped = env_val.strip()
            last4 = stripped[-4:] if len(stripped) >= 4 else stripped
            return {"status": "env", "last4": last4, "updated_at": None}

    return {"status": "missing", "last4": None, "updated_at": None}


def _validate_tier_config(tier_name: str, cfg: Dict[str, Any]) -> Dict[str, Any]:
    clean: Dict[str, Any] = {}

    provider = cfg.get("provider")
    if not provider or provider not in VALID_PROVIDERS:
        raise ValueError(f"{tier_name} provider must be one of {sorted(VALID_PROVIDERS)}, got '{provider}'")
    clean["provider"] = provider

    model = cfg.get("model")
    if not model or not str(model).strip():
        raise ValueError(f"{tier_name} model cannot be empty")
    clean["model"] = str(model).strip()

    if provider == "openai_compat":
        base_url = cfg.get("base_url")
        if not base_url or not str(base_url).strip():
            raise ValueError(f"{tier_name} provider 'openai_compat' requires a non-empty 'base_url'")
        clean["base_url"] = str(base_url).strip()

    if "temperature" in cfg and cfg["temperature"] is not None:
        try:
            temp = float(cfg["temperature"])
            if not (0.0 <= temp <= 2.0):
                raise ValueError
            clean["temperature"] = temp
        except Exception:
            raise ValueError(f"{tier_name} temperature must be a float between 0.0 and 2.0")

    if "timeout_s" in cfg and cfg["timeout_s"] is not None:
        try:
            timeout = int(cfg["timeout_s"])
            if not (1 <= timeout <= 600):
                raise ValueError
            clean["timeout_s"] = timeout
        except Exception:
            raise ValueError(f"{tier_name} timeout_s must be an integer between 1 and 600")

    if "max_tokens" in cfg and cfg["max_tokens"] is not None:
        try:
            max_tok = int(cfg["max_tokens"])
            if not (1 <= max_tok <= 128000):
                raise ValueError
            clean["max_tokens"] = max_tok
        except Exception:
            raise ValueError(f"{tier_name} max_tokens must be an integer between 1 and 128000")

    if "thinking_level" in cfg and cfg["thinking_level"] is not None:
        raw_level = str(cfg["thinking_level"]).strip().lower()
        if raw_level:
            if raw_level not in VALID_THINKING_LEVELS:
                raise ValueError(
                    f"{tier_name} thinking_level must be one of {sorted(VALID_THINKING_LEVELS)}, got '{cfg['thinking_level']}'"
                )
            clean["thinking_level"] = raw_level

    if "api_key_env" in cfg and cfg["api_key_env"]:
        clean["api_key_env"] = str(cfg["api_key_env"]).strip()

    return clean


def normalize_video_engine(engine: str) -> str:
    """Normalize and validate a video engine name.

    Strips and lowercases the input, maps legacy aliases (e.g. 'claude_code' -> 'ai_code',
    'veo' -> 'google_video'), and validates against VALID_VIDEO_ENGINES.
    Raises ValueError for unknown engines.
    """
    if not isinstance(engine, str):
        raise ValueError(
            f"Invalid video_engine: {engine!r}. Must be one of {sorted(VALID_VIDEO_ENGINES)}."
        )
    cleaned = engine.strip().lower()
    cleaned = VIDEO_ENGINE_ALIASES.get(cleaned, cleaned)
    if cleaned not in VALID_VIDEO_ENGINES:
        raise ValueError(
            f"Invalid video_engine: '{engine}'. Must be one of {sorted(VALID_VIDEO_ENGINES)}."
        )
    return cleaned


def _validate_video_settings_fields(updates: Dict[str, Any]) -> Dict[str, Any]:
    clean: Dict[str, Any] = {}

    if "video_engine" in updates and updates["video_engine"] is not None:
        clean["video_engine"] = normalize_video_engine(updates["video_engine"])

    if "google_video_model" in updates:
        raw_model = updates["google_video_model"]
        if not isinstance(raw_model, str):
            raise ValueError("google_video_model must be a string")
        clean["google_video_model"] = raw_model.strip()

    if "google_video_resolution" in updates:
        raw_res = updates["google_video_resolution"]
        if not isinstance(raw_res, str):
            raise ValueError(
                f"google_video_resolution must be one of {sorted(VALID_GOOGLE_VIDEO_RESOLUTIONS)}"
            )
        res = raw_res.strip().lower()
        if res not in VALID_GOOGLE_VIDEO_RESOLUTIONS:
            raise ValueError(
                f"Invalid google_video_resolution '{raw_res}'. "
                f"Must be one of {sorted(VALID_GOOGLE_VIDEO_RESOLUTIONS)}."
            )
        clean["google_video_resolution"] = res

    if "google_video_max_clips" in updates:
        raw_clips = updates["google_video_max_clips"]
        if isinstance(raw_clips, bool):
            raise ValueError("google_video_max_clips must be a positive integer (>= 1)")
        if isinstance(raw_clips, float) and not raw_clips.is_integer():
            raise ValueError("google_video_max_clips must be a positive integer (>= 1)")
        try:
            clips = int(raw_clips)
        except Exception:
            raise ValueError("google_video_max_clips must be a positive integer (>= 1)")
        if clips < 1:
            raise ValueError("google_video_max_clips must be a positive integer (>= 1)")
        clean["google_video_max_clips"] = clips

    for cost_field in ("google_video_cost_cap_usd", "google_video_cost_per_second_usd"):
        if cost_field in updates:
            raw_val = updates[cost_field]
            if isinstance(raw_val, bool):
                raise ValueError(f"{cost_field} must be a non-negative float (>= 0.0)")
            try:
                val = float(raw_val)
            except Exception:
                raise ValueError(f"{cost_field} must be a non-negative float (>= 0.0)")
            if not math.isfinite(val) or val < 0.0:
                raise ValueError(f"{cost_field} must be a non-negative float (>= 0.0)")
            clean[cost_field] = val

    return clean


def get_video_settings(
    user_id: str = "local",
    config_path: Union[str, Path] = "config/agents.yaml",
    db_path: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    """Resolve effective video engine settings for video_gen."""
    eff = get_effective_config("video_gen", user_id=user_id, config_path=config_path, db_path=db_path)
    eff_sources = eff.get("sources", {})

    raw_engine = eff.get("video_engine")
    if raw_engine is None or (isinstance(raw_engine, str) and not raw_engine.strip()):
        video_engine = DEFAULT_VIDEO_ENGINE
    else:
        video_engine = normalize_video_engine(str(raw_engine))

    raw_model = eff.get("google_video_model")
    google_video_model = (
        DEFAULT_GOOGLE_VIDEO_MODEL if raw_model is None else str(raw_model).strip()
    )

    raw_res = eff.get("google_video_resolution")
    if raw_res is None or (isinstance(raw_res, str) and not raw_res.strip()):
        google_video_resolution = DEFAULT_GOOGLE_VIDEO_RESOLUTION
    else:
        res_clean = str(raw_res).strip().lower()
        google_video_resolution = (
            res_clean if res_clean in VALID_GOOGLE_VIDEO_RESOLUTIONS else DEFAULT_GOOGLE_VIDEO_RESOLUTION
        )

    raw_per_sec = eff.get("google_video_cost_per_second_usd")
    google_video_cost_per_second_usd = (
        DEFAULT_GOOGLE_VIDEO_COST_PER_SECOND_USD if raw_per_sec is None else float(raw_per_sec)
    )

    raw_clips = eff.get("google_video_max_clips")
    google_video_max_clips = DEFAULT_GOOGLE_VIDEO_MAX_CLIPS if raw_clips is None else int(raw_clips)

    raw_cap = eff.get("google_video_cost_cap_usd")
    google_video_cost_cap_usd = DEFAULT_GOOGLE_VIDEO_COST_CAP_USD if raw_cap is None else float(raw_cap)

    sources = {
        field: eff_sources.get(field, "default")
        for field in (
            "video_engine",
            "google_video_model",
            "google_video_resolution",
            "google_video_cost_per_second_usd",
            "google_video_max_clips",
            "google_video_cost_cap_usd",
        )
    }

    return {
        "video_engine": video_engine,
        "google_video_model": google_video_model,
        "google_video_resolution": google_video_resolution,
        "google_video_cost_per_second_usd": google_video_cost_per_second_usd,
        "google_video_max_clips": google_video_max_clips,
        "google_video_cost_cap_usd": google_video_cost_cap_usd,
        "sources": sources,
    }


def save_video_settings(
    updates: Dict[str, Any],
    user_id: str = "local",
    db_path: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    """Validate and save video engine settings for video_gen without clobbering LLM fields."""
    if not isinstance(updates, dict):
        raise ValueError("updates must be a dictionary")

    validated = _validate_video_settings_fields(updates)
    existing = dict(store.get_agent_settings("video_gen", user_id, db_path) or {})
    existing.update(validated)
    store.save_agent_settings("video_gen", user_id, existing, db_path)
    return get_video_settings(user_id=user_id, db_path=db_path)


def save_agent_config(
    agent: str,
    user_id: str = "local",
    cfg: Optional[Dict[str, Any]] = None,
    db_path: Optional[Union[str, Path]] = None,
) -> None:
    """Validate and save user configuration overrides for an agent."""
    if agent not in VALID_AGENTS:
        raise ValueError(f"Unknown agent: '{agent}'. Allowed agents: {sorted(VALID_AGENTS)}")

    cfg = cfg or {}
    clean_primary = _validate_tier_config("Primary", cfg)

    clean_cfg = clean_primary
    if "backup" in cfg and isinstance(cfg["backup"], dict) and cfg["backup"]:
        clean_backup = _validate_tier_config("Backup", cfg["backup"])
        clean_cfg["backup"] = clean_backup

    # Validate video engine fields if provided, and preserve existing ones for video_gen
    if agent == "video_gen":
        existing = store.get_agent_settings(agent, user_id, db_path) or {}
        for field in _VIDEO_ENGINE_FIELDS:
            if field in existing:
                clean_cfg[field] = existing[field]
    if any(field in cfg for field in _VIDEO_ENGINE_FIELDS):
        clean_cfg.update(_validate_video_settings_fields(cfg))

    store.save_agent_settings(agent, user_id, clean_cfg, db_path)


def reset_agent_config(
    agent: str,
    user_id: str = "local",
    db_path: Optional[Union[str, Path]] = None,
) -> bool:
    """Reset an agent's configuration back to YAML defaults."""
    if agent not in VALID_AGENTS:
        raise ValueError(f"Unknown agent: '{agent}'. Allowed agents: {sorted(VALID_AGENTS)}")
    return store.delete_agent_settings(agent, user_id, db_path)


def set_api_key(
    key_name: str,
    key_value: str,
    user_id: str = "local",
    db_path: Optional[Union[str, Path]] = None,
) -> None:
    """Encrypt and store an API key."""
    if not key_name or not key_name.strip():
        raise ValueError("Key name cannot be empty")
    if not key_value or not key_value.strip():
        raise ValueError("Key value cannot be empty")

    name = key_name.strip()
    val = key_value.strip()

    ciphertext = crypto.encrypt(val)
    last4 = val[-4:] if len(val) >= 4 else val

    store.save_api_key(name, user_id, ciphertext, last4, db_path)


def delete_api_key(
    key_name: str,
    user_id: str = "local",
    db_path: Optional[Union[str, Path]] = None,
) -> bool:
    """Delete an API key from the database."""
    return store.delete_api_key(key_name, user_id, db_path)


def _redact_secrets(text: str, user_id: str = "local", db_path: Optional[Union[str, Path]] = None) -> str:
    """Redact sensitive keys from text/error messages."""
    redacted = text
    # Known regex patterns
    redacted = re.sub(r"AIzaSy[A-Za-z0-9_-]{33}", "***REDACTED***", redacted)
    redacted = re.sub(r"sk-[A-Za-z0-9_-]{20,}", "***REDACTED***", redacted)

    # Check active keys from store for this user
    for k_rec in store.list_api_keys(user_id, db_path):
        val = resolve_api_key(k_rec["key_name"], user_id, db_path)
        if val and len(val) >= 8 and val in redacted:
            redacted = redacted.replace(val, "***REDACTED***")

    # Include server env secrets only for the local single-user context
    if user_id == "local":
        for env_k, env_v in os.environ.items():
            if ("KEY" in env_k or "TOKEN" in env_k or "SECRET" in env_k) and len(env_v) >= 8:
                if env_v in redacted:
                    redacted = redacted.replace(env_v, "***REDACTED***")

    return redacted


# ----------------------------------------------------------------------
# Social Accounts (encrypted per user)
# ----------------------------------------------------------------------
def _normalize_platform(platform: str) -> str:
    clean = (platform or "").strip().lower() if isinstance(platform, str) else ""
    if not clean:
        raise ValueError("Platform name cannot be empty")
    return clean


def _token_last4(token: Optional[str]) -> Optional[str]:
    if not token:
        return None
    stripped = token.strip()
    if not stripped:
        return None
    return stripped[-4:] if len(stripped) >= 4 else stripped


def set_social_account(
    platform: str,
    account_id: str,
    access_token: str,
    expires_at: Optional[str] = None,
    metadata: Optional[Dict[str, Any]] = None,
    user_id: str = "local",
    db_path: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    """Encrypt and save social account credentials for a user and platform."""
    plat = _normalize_platform(platform)
    acct_id = (account_id or "").strip() if isinstance(account_id, str) else ""
    token = (access_token or "").strip() if isinstance(access_token, str) else ""
    if not acct_id:
        raise ValueError("account_id cannot be empty")
    if not token:
        raise ValueError("access_token cannot be empty")

    encrypted_token = crypto.encrypt(token)
    store.save_social_account(
        platform=plat,
        user_id=user_id,
        account_id=acct_id,
        encrypted_token=encrypted_token,
        expires_at=expires_at.strip() if isinstance(expires_at, str) and expires_at.strip() else None,
        metadata=metadata,
        db_path=db_path,
    )
    return get_social_account_status(plat, user_id=user_id, db_path=db_path)


def get_social_account(
    platform: str,
    user_id: str = "local",
    db_path: Optional[Union[str, Path]] = None,
) -> Optional[Dict[str, Any]]:
    """Retrieve decrypted social account credentials for a user and platform.

    Falls back to .env (META_ACCESS_TOKEN, IG_USER_ID, META_TOKEN_EXPIRES_AT)
    ONLY when user_id == "local" and platform == "instagram".
    For any other user_id, returns None if not saved for that user.
    """
    plat = _normalize_platform(platform)
    record = store.get_social_account_record(plat, user_id, db_path=db_path)
    if record is not None:
        try:
            decrypted = crypto.decrypt(record["encrypted_token"])
        except Exception:
            if user_id != "local":
                return None
            decrypted = None
        if decrypted is not None:
            return {
                "platform": plat,
                "account_id": record["account_id"],
                "access_token": decrypted,
                "expires_at": record.get("expires_at"),
                "metadata": record.get("metadata") or {},
                "source": "saved",
                "updated_at": record.get("updated_at"),
            }

    if user_id == "local" and plat == "instagram":
        from core.env import load_project_env
        load_project_env()
        token = (os.getenv("META_ACCESS_TOKEN") or "").strip()
        ig_user_id = (os.getenv("IG_USER_ID") or "").strip()
        expires_at = (os.getenv("META_TOKEN_EXPIRES_AT") or "").strip() or None
        if token and ig_user_id:
            return {
                "platform": "instagram",
                "account_id": ig_user_id,
                "access_token": token,
                "expires_at": expires_at,
                "metadata": {},
                "source": "env",
                "updated_at": None,
            }

    return None


def get_social_account_status(
    platform: str,
    user_id: str = "local",
    db_path: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    """Return masked status metadata for a social account (never returns plaintext token)."""
    plat = _normalize_platform(platform)
    record = store.get_social_account_record(plat, user_id, db_path=db_path)
    if record is not None:
        last4: Optional[str] = None
        configured = True
        try:
            decrypted = crypto.decrypt(record["encrypted_token"])
            last4 = _token_last4(decrypted)
        except Exception:
            configured = False
        return {
            "platform": plat,
            "configured": configured,
            "account_id": record["account_id"],
            "expires_at": record.get("expires_at"),
            "last4": last4,
            "source": "saved",
            "updated_at": record.get("updated_at"),
            "metadata": record.get("metadata") or {},
        }

    if user_id == "local" and plat == "instagram":
        from core.env import load_project_env
        load_project_env()
        token = (os.getenv("META_ACCESS_TOKEN") or "").strip()
        ig_user_id = (os.getenv("IG_USER_ID") or "").strip()
        expires_at = (os.getenv("META_TOKEN_EXPIRES_AT") or "").strip() or None
        if token and ig_user_id:
            return {
                "platform": "instagram",
                "configured": True,
                "account_id": ig_user_id,
                "expires_at": expires_at,
                "last4": _token_last4(token),
                "source": "env",
                "updated_at": None,
                "metadata": {},
            }

    return {
        "platform": plat,
        "configured": False,
        "account_id": None,
        "expires_at": None,
        "last4": None,
        "source": "missing",
        "updated_at": None,
        "metadata": {},
    }


def delete_social_account(
    platform: str,
    user_id: str = "local",
    db_path: Optional[Union[str, Path]] = None,
) -> bool:
    """Delete a user's saved social account record for a platform."""
    plat = _normalize_platform(platform)
    return store.delete_social_account(plat, user_id, db_path=db_path)


def list_social_accounts(
    user_id: str = "local",
    db_path: Optional[Union[str, Path]] = None,
) -> List[Dict[str, Any]]:
    """List masked social account statuses for a user (never returns plaintext tokens)."""
    records = store.list_social_accounts(user_id, db_path=db_path)
    return [
        get_social_account_status(rec["platform"], user_id=user_id, db_path=db_path)
        for rec in records
    ]


def test_connection(
    agent: str,
    tier: str = "primary",
    user_id: str = "local",
    db_path: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    """Perform a single probe LLM call with backup DISABLED to verify provider connectivity."""
    from core.llm.gateway import complete

    eff = get_effective_config(agent, user_id, db_path=db_path)
    if tier == "backup":
        tier_cfg = eff.get("backup", {})
    else:
        tier_cfg = {
            k: v
            for k, v in eff.items()
            if k not in ("backup", "sources") and k not in _VIDEO_ENGINE_FIELDS
        }

    target_provider = tier_cfg.get("provider", "gemini")
    target_model = tier_cfg.get("model", "")

    if not target_model:
        return {
            "ok": False,
            "provider": target_provider,
            "model": "",
            "tokens_in": 0,
            "tokens_out": 0,
            "latency_ms": 0,
            "cost_usd": 0.0,
            "error": f"No model configured for agent '{agent}' {tier} tier",
        }

    start = time.perf_counter()
    try:
        # Override call to strictly test the target tier without fallback
        resp = complete(
            agent=agent,
            messages=[{"role": "user", "content": "Respond with 'pong'"}],
            user_id=user_id,
            db_path=db_path,
            backup={"model": ""},
            **tier_cfg,
        )
        latency_ms = resp.latency_ms
        return {
            "ok": True,
            "provider": resp.provider,
            "model": resp.model,
            "tokens_in": resp.tokens_in,
            "tokens_out": resp.tokens_out,
            "latency_ms": latency_ms,
            "cost_usd": resp.cost_usd,
            "error": None,
        }
    except Exception as e:
        elapsed_ms = int((time.perf_counter() - start) * 1000)
        raw_error = str(e)
        redacted_err = _redact_secrets(raw_error, user_id, db_path)
        return {
            "ok": False,
            "provider": target_provider,
            "model": target_model,
            "tokens_in": 0,
            "tokens_out": 0,
            "latency_ms": elapsed_ms,
            "cost_usd": 0.0,
            "error": redacted_err,
        }


def last_calls(
    agent: str,
    user_id: str = "local",
    limit: int = 10,
    db_path: Optional[Union[str, Path]] = None,
) -> List[Dict[str, Any]]:
    """Retrieve the most recent LLM execution records for an agent with IST 12-hour timestamps."""
    from core.llm.db import list_llm_calls

    rows = list_llm_calls(user_id=user_id, agent=agent, limit=limit, db_path=db_path)
    ist_tz = timezone(timedelta(hours=5, minutes=30))
    results = []
    for row in rows:
        ts_str = row["ts"]
        try:
            dt = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
            ist_dt = dt.astimezone(ist_tz)
            formatted_ts = ist_dt.strftime("%d %b %Y, %I:%M:%S %p")
        except Exception:
            formatted_ts = ts_str

        results.append({
            "ts": formatted_ts,
            "provider": row["provider"],
            "model": row["model"],
            "tier": "backup" if row["backup_used"] else "primary",
            "success": bool(row["success"]),
            "latency_ms": row["latency_ms"],
            "cost_usd": row["cost_usd"],
            "error": row["error"],
        })
    return results
