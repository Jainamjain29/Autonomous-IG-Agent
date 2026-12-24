"""Usage logging for LLM calls to data/core.db.

CRITICAL: Never store prompts or responses. Only store usage metadata, token
counts, cost, latency, and status flags.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict, List, Optional


def get_core_db_path(db_path: Optional[str | Path] = None) -> Path:
    if db_path is not None:
        return Path(db_path)
    from core.env import load_project_env
    load_project_env()
    env_path = os.getenv("CORE_DB_PATH")
    if env_path:
        return Path(env_path)
    project_root = Path(__file__).resolve().parent.parent.parent
    return project_root / "data" / "core.db"


def init_core_db(db_path: Optional[str | Path] = None) -> Path:
    """Initialize core database and llm_calls table."""
    from core.storage.sqlite_local import LocalSQLiteStorage

    return LocalSQLiteStorage(db_path=get_core_db_path(db_path)).init_core_db()


def log_llm_call(
    agent: str,
    provider: str,
    model: str,
    tokens_in: int,
    tokens_out: int,
    cost_usd: Optional[float],
    latency_ms: int,
    success: bool,
    backup_used: bool = False,
    run_id: Optional[str] = None,
    error: Optional[str] = None,
    db_path: Optional[str | Path] = None,
    user_id: str = "local",
) -> None:
    """Log an LLM call's usage metadata via the active storage backend.

    Prompt and response text are intentionally excluded to protect privacy
    and keep storage light.
    """
    from core.storage import get_storage

    storage = get_storage(db_path=db_path)
    storage.log_llm_call(
        agent=agent,
        provider=provider,
        model=model,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        cost_usd=cost_usd,
        latency_ms=latency_ms,
        success=success,
        backup_used=backup_used,
        run_id=run_id,
        error=error,
        user_id=user_id,
    )


def list_llm_calls(
    user_id: str = "local",
    agent: Optional[str] = None,
    limit: int = 10,
    run_id: Optional[str] = None,
    db_path: Optional[str | Path] = None,
) -> List[Dict[str, Any]]:
    """List recent LLM usage metadata records scoped by user_id."""
    from core.storage import get_storage

    storage = get_storage(db_path=db_path)
    return storage.list_llm_calls(
        user_id=user_id,
        agent=agent,
        limit=limit,
        run_id=run_id,
    )
