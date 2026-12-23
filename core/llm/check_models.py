"""Read-only checker verifying Gemini models in config/agents.yaml exist for the key.

Usage:
    python -m core.llm.check_models
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests
import yaml

from core.env import PROJECT_ROOT, load_project_env

GEMINI_MODELS_URL = "https://generativelanguage.googleapis.com/v1beta/models"


def list_available_gemini_models(
    api_key: str,
    timeout_s: int = 30,
) -> List[str]:
    """Return sorted model IDs (without 'models/' prefix) available to api_key."""
    if not api_key or not api_key.strip():
        raise ValueError("GEMINI_API_KEY is missing. Configure it in AI Settings or .env.")

    models: List[str] = []
    page_token: Optional[str] = None
    headers = {"x-goog-api-key": api_key.strip()}

    while True:
        params: Dict[str, Any] = {"pageSize": 200}
        if page_token:
            params["pageToken"] = page_token
        resp = requests.get(GEMINI_MODELS_URL, headers=headers, params=params, timeout=timeout_s)
        if resp.status_code != 200:
            raise RuntimeError(f"Gemini models list failed (HTTP {resp.status_code}).")
        data = resp.json()
        for entry in data.get("models", []):
            name = str(entry.get("name", "")).strip()
            if name.startswith("models/"):
                name = name[len("models/"):]
            if name:
                models.append(name)
        page_token = data.get("nextPageToken")
        if not page_token:
            break

    return sorted(set(models))


def collect_configured_models(config_path: Optional[Path | str] = None) -> List[Tuple[str, str, str, str]]:
    """Return list of (scope, tier, provider, model) tuples from config/agents.yaml."""
    path = Path(config_path) if config_path is not None else PROJECT_ROOT / "config" / "agents.yaml"
    with open(path, "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}

    rows: List[Tuple[str, str, str, str]] = []

    def _add(scope: str, tier: str, section: Dict[str, Any]) -> None:
        if not isinstance(section, dict):
            return
        provider = str(section.get("provider", "")).strip()
        model = str(section.get("model", "")).strip()
        if model:
            rows.append((scope, tier, provider, model))

    defaults = cfg.get("defaults", {}) or {}
    _add("defaults", "primary", defaults)
    _add("defaults", "backup", defaults.get("backup", {}))

    for agent_name, agent_cfg in (cfg.get("agents", {}) or {}).items():
        _add(agent_name, "primary", agent_cfg)
        _add(agent_name, "backup", (agent_cfg or {}).get("backup", {}))

    return rows


def check_models(
    api_key: Optional[str] = None,
    config_path: Optional[Path | str] = None,
    timeout_s: int = 30,
) -> Dict[str, Any]:
    """Compare configured Gemini models against the live available model list."""
    load_project_env()
    key = api_key
    if not key:
        from core.settings.service import resolve_api_key
        key = resolve_api_key("GEMINI_API_KEY")
    if not key:
        raise ValueError("GEMINI_API_KEY is missing. Configure it in AI Settings or .env.")

    available = list_available_gemini_models(key, timeout_s=timeout_s)
    available_set = set(available)
    configured = collect_configured_models(config_path=config_path)

    results: List[Dict[str, Any]] = []
    missing_count = 0
    for scope, tier, provider, model in configured:
        clean_model = model.removeprefix("models/")
        if provider.lower() != "gemini":
            status = "skipped_non_gemini"
            exists: Optional[bool] = None
        elif clean_model in available_set:
            status = "ok"
            exists = True
        else:
            status = "missing"
            exists = False
            missing_count += 1
        results.append({
            "scope": scope,
            "tier": tier,
            "provider": provider,
            "model": clean_model,
            "exists": exists,
            "status": status,
        })

    return {
        "available_models": available,
        "checks": results,
        "missing_count": missing_count,
    }


def main() -> int:
    try:
        report = check_models()
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    print(f"Available Gemini models ({len(report['available_models'])}):")
    for m in report["available_models"]:
        print(f"  - {m}")

    print("\nConfig check (config/agents.yaml):")
    for row in report["checks"]:
        label = {
            "ok": "FOUND",
            "missing": "MISSING",
            "skipped_non_gemini": "SKIPPED (non-gemini)",
        }[row["status"]]
        print(f"  [{label}] {row['scope']}.{row['tier']}: {row['provider']} / {row['model']}")

    if report["missing_count"] > 0:
        print(f"\nMissing Gemini models: {report['missing_count']}")
        return 1

    print("\nAll configured Gemini models were found.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
