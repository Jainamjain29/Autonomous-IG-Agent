"""Central project .env loader with test opt-out support.

Loads <project_root>/.env at most once per process without overriding
environment variables that are already set. Works from any working directory.
Tests set IG_AGENT_DISABLE_DOTENV=1 so they never read a developer's real .env.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DISABLE_DOTENV_ENV = "IG_AGENT_DISABLE_DOTENV"

_loaded: bool = False


def _is_disabled() -> bool:
    val = os.getenv(DISABLE_DOTENV_ENV, "").strip().lower()
    return val in ("1", "true", "yes", "on")


def get_dotenv_path(dotenv_path: Optional[Path | str] = None) -> Path:
    """Return path to the project-root .env file."""
    if dotenv_path is not None:
        return Path(dotenv_path)
    return PROJECT_ROOT / ".env"


def load_project_env(force: bool = False, dotenv_path: Optional[Path | str] = None) -> bool:
    """Load <project_root>/.env once without overriding existing env vars.

    Returns True if loading ran (or was already loaded), False if disabled by
    IG_AGENT_DISABLE_DOTENV or if the .env file does not exist.
    """
    global _loaded

    if _is_disabled():
        return False

    if _loaded and not force and dotenv_path is None:
        return True

    target = get_dotenv_path(dotenv_path)
    if dotenv_path is None:
        _loaded = True

    if not target.exists():
        return False

    load_dotenv(dotenv_path=target, override=False)
    return True


def reset_env_loader() -> None:
    """Reset the one-time load guard (intended for tests)."""
    global _loaded
    _loaded = False
