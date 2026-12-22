"""High-level service interface for managing agent configurations, API keys, and testing connections."""
from __future__ import annotations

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

NON_SECRET_FIELDS: Set[str] = {
    "provider",
    "model",
    "base_url",
    "api_key_env",
    "temperature",
    "timeout_s",
    "max_tokens",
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
    """Resolve an API key's plaintext value (saved encrypted key takes precedence over .env)."""
    # 1. Check encrypted database store
    record = store.get_api_key_record(key_name, user_id, db_path)
    if record is not None:
        try:
            return crypto.decrypt(record["ciphertext"])
        except Exception:
            pass

    # 2. Check environment variable (.env)
    env_val = os.getenv(key_name)
    if env_val and env_val.strip():
        return env_val.strip()

    return None


def get_api_key_status(
    key_name: str,
    user_id: str = "local",
    db_path: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    """Return the status ('saved', 'env', 'missing') and last4 digits of an API key."""
    record = store.get_api_key_record(key_name, user_id, db_path)
    if record is not None:
        return {"status": "saved", "last4": record["last4"], "updated_at": record["updated_at"]}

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

    if "api_key_env" in cfg and cfg["api_key_env"]:
        clean["api_key_env"] = str(cfg["api_key_env"]).strip()

    return clean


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

    # Check active keys from store and env
    for k_rec in store.list_api_keys(user_id, db_path):
        val = resolve_api_key(k_rec["key_name"], user_id, db_path)
        if val and len(val) >= 8 and val in redacted:
            redacted = redacted.replace(val, "***REDACTED***")

    for env_k, env_v in os.environ.items():
        if ("KEY" in env_k or "TOKEN" in env_k or "SECRET" in env_k) and len(env_v) >= 8:
            if env_v in redacted:
                redacted = redacted.replace(env_v, "***REDACTED***")

    return redacted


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
        tier_cfg = {k: v for k, v in eff.items() if k not in ("backup", "sources")}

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
    import sqlite3
    from core.llm.db import get_core_db_path

    path = get_core_db_path(db_path)
    if not path.exists():
        return []

    conn = sqlite3.connect(path, timeout=10.0)
    ist_tz = timezone(timedelta(hours=5, minutes=30))

    try:
        cursor = conn.execute(
            """
            SELECT ts, provider, model, backup_used, success, latency_ms, cost_usd, error
            FROM llm_calls
            WHERE agent = ? AND (user_id = ? OR user_id IS NULL)
            ORDER BY id DESC
            LIMIT ?
            """,
            (agent, user_id, limit),
        )

        rows = cursor.fetchall()
        results = []
        for ts_str, provider, model, backup_used, success, latency_ms, cost_usd, error in rows:
            # Parse timestamp to IST 12-hour
            try:
                dt = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
                ist_dt = dt.astimezone(ist_tz)
                formatted_ts = ist_dt.strftime("%d %b %Y, %I:%M:%S %p")
            except Exception:
                formatted_ts = ts_str

            results.append({
                "ts": formatted_ts,
                "provider": provider,
                "model": model,
                "tier": "backup" if backup_used else "primary",
                "success": bool(success),
                "latency_ms": latency_ms,
                "cost_usd": cost_usd,
                "error": error,
            })
        return results
    finally:
        conn.close()
