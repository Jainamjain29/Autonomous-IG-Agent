"""Database storage for agent configurations and encrypted API keys in core.db."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

from core.llm.db import get_core_db_path, init_core_db


def init_settings_db(db_path: Optional[Union[str, Path]] = None) -> Path:
    """Initialize settings tables in core.db (along with llm_calls)."""
    path = init_core_db(db_path)

    conn = sqlite3.connect(path, timeout=10.0)
    try:
        with conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS agent_settings (
                    user_id TEXT NOT NULL,
                    agent TEXT NOT NULL,
                    config_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (user_id, agent)
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS api_keys (
                    user_id TEXT NOT NULL,
                    key_name TEXT NOT NULL,
                    ciphertext TEXT NOT NULL,
                    last4 TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (user_id, key_name)
                )
            """)
    finally:
        conn.close()
    return path


def save_agent_settings(
    agent: str,
    user_id: str,
    config: Dict[str, Any],
    db_path: Optional[Union[str, Path]] = None,
) -> None:
    """Save or update non-secret agent configuration for a user."""
    path = init_settings_db(db_path)
    now_utc = datetime.now(timezone.utc).isoformat()
    config_json = json.dumps(config, sort_keys=True)

    conn = sqlite3.connect(path, timeout=10.0)
    try:
        with conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO agent_settings (user_id, agent, config_json, updated_at)
                VALUES (?, ?, ?, ?)
                """,
                (user_id, agent, config_json, now_utc),
            )
    finally:
        conn.close()


def get_agent_settings(
    agent: str,
    user_id: str,
    db_path: Optional[Union[str, Path]] = None,
) -> Optional[Dict[str, Any]]:
    """Retrieve saved agent configuration for a user, or None if not set."""
    path = init_settings_db(db_path)

    conn = sqlite3.connect(path, timeout=10.0)
    try:
        cursor = conn.execute(
            "SELECT config_json FROM agent_settings WHERE user_id = ? AND agent = ?",
            (user_id, agent),
        )
        row = cursor.fetchone()
        if not row:
            return None
        return json.loads(row[0])
    finally:
        conn.close()


def delete_agent_settings(
    agent: str,
    user_id: str,
    db_path: Optional[Union[str, Path]] = None,
) -> bool:
    """Delete saved agent settings, reverting to defaults. Returns True if deleted."""
    path = init_settings_db(db_path)

    conn = sqlite3.connect(path, timeout=10.0)
    try:
        with conn:
            cursor = conn.execute(
                "DELETE FROM agent_settings WHERE user_id = ? AND agent = ?",
                (user_id, agent),
            )
            return cursor.rowcount > 0
    finally:
        conn.close()


def list_agent_settings(
    user_id: str,
    db_path: Optional[Union[str, Path]] = None,
) -> Dict[str, Dict[str, Any]]:
    """List all saved agent configurations for a user."""
    path = init_settings_db(db_path)

    conn = sqlite3.connect(path, timeout=10.0)
    try:
        cursor = conn.execute(
            "SELECT agent, config_json FROM agent_settings WHERE user_id = ?",
            (user_id,),
        )
        results = {}
        for agent, config_json in cursor.fetchall():
            results[agent] = json.loads(config_json)
        return results
    finally:
        conn.close()


def save_api_key(
    key_name: str,
    user_id: str,
    ciphertext: str,
    last4: str,
    db_path: Optional[Union[str, Path]] = None,
) -> None:
    """Store encrypted API key ciphertext and last4 digits."""
    path = init_settings_db(db_path)
    now_utc = datetime.now(timezone.utc).isoformat()

    conn = sqlite3.connect(path, timeout=10.0)
    try:
        with conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO api_keys (user_id, key_name, ciphertext, last4, updated_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (user_id, key_name, ciphertext, last4, now_utc),
            )
    finally:
        conn.close()


def get_api_key_record(
    key_name: str,
    user_id: str,
    db_path: Optional[Union[str, Path]] = None,
) -> Optional[Dict[str, Any]]:
    """Retrieve the encrypted record (ciphertext, last4, updated_at) for an API key."""
    path = init_settings_db(db_path)

    conn = sqlite3.connect(path, timeout=10.0)
    try:
        cursor = conn.execute(
            "SELECT ciphertext, last4, updated_at FROM api_keys WHERE user_id = ? AND key_name = ?",
            (user_id, key_name),
        )
        row = cursor.fetchone()
        if not row:
            return None
        return {"ciphertext": row[0], "last4": row[1], "updated_at": row[2]}
    finally:
        conn.close()


def delete_api_key(
    key_name: str,
    user_id: str,
    db_path: Optional[Union[str, Path]] = None,
) -> bool:
    """Delete an API key from the database."""
    path = init_settings_db(db_path)

    conn = sqlite3.connect(path, timeout=10.0)
    try:
        with conn:
            cursor = conn.execute(
                "DELETE FROM api_keys WHERE user_id = ? AND key_name = ?",
                (user_id, key_name),
            )
            return cursor.rowcount > 0
    finally:
        conn.close()


def list_api_keys(
    user_id: str,
    db_path: Optional[Union[str, Path]] = None,
) -> List[Dict[str, Any]]:
    """List all API keys for a user without returning ciphertext."""
    path = init_settings_db(db_path)

    conn = sqlite3.connect(path, timeout=10.0)
    try:
        cursor = conn.execute(
            "SELECT key_name, last4, updated_at FROM api_keys WHERE user_id = ? ORDER BY key_name ASC",
            (user_id,),
        )
        return [
            {"key_name": row[0], "last4": row[1], "updated_at": row[2]}
            for row in cursor.fetchall()
        ]
    finally:
        conn.close()
