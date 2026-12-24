"""Model pricing lookup and cost calculation."""
from __future__ import annotations

from pathlib import Path
from typing import Dict, Optional
import yaml

_PRICES_CACHE: Optional[Dict[str, Dict[str, float]]] = None


def load_model_prices(config_path: str | Path = "config/model_prices.yaml") -> Dict[str, Dict[str, float]]:
    """Load model pricing from YAML file."""
    global _PRICES_CACHE
    use_default_cache = str(config_path) == "config/model_prices.yaml"
    if use_default_cache and _PRICES_CACHE is not None:
        return _PRICES_CACHE

    path = Path(config_path)
    if not path.is_absolute() and not path.exists():
        project_root = Path(__file__).resolve().parent.parent.parent
        candidate = project_root / config_path
        if candidate.exists():
            path = candidate

    if not path.exists():
        if use_default_cache:
            _PRICES_CACHE = {}
        return {}

    with open(path, "r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}

    prices: Dict[str, Dict[str, float]] = {}
    for model, p in data.items():
        if model.lower() == "default":
            continue
        if isinstance(p, dict) and "input_per_m" in p and "output_per_m" in p:
            prices[model.lower()] = {
                "input_per_m": float(p["input_per_m"]),
                "output_per_m": float(p["output_per_m"]),
            }
    if use_default_cache:
        _PRICES_CACHE = prices
    return prices


def calculate_cost_usd(model: str, tokens_in: int, tokens_out: int) -> Optional[float]:
    """Calculate the total cost in USD for the given input and output tokens.

    Returns None when the model is not present in config/model_prices.yaml.
    """
    prices = load_model_prices()
    model_key = (model or "").strip().lower()
    if model_key.startswith("models/"):
        model_key = model_key[len("models/"):]

    pricing = prices.get(model_key)
    if pricing is None:
        return None

    cost_in = (tokens_in * pricing["input_per_m"]) / 1_000_000.0
    cost_out = (tokens_out * pricing["output_per_m"]) / 1_000_000.0
    return round(cost_in + cost_out, 8)


def format_cost_usd(cost_usd: Optional[float]) -> str:
    """Format a USD cost for display, returning 'cost unknown' when None."""
    if cost_usd is None:
        return "cost unknown"
    return f"${cost_usd:.6f}"
