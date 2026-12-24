"""Database storage for agent configurations, encrypted API keys, and social accounts."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional, Union

from core.llm.db import get_core_db_path
from core.storage import get_storage
from core.storage.sqlite_local import LocalSQLiteStorage


def init_settings_db(db_path: Optional[Union[str, Path]] = None) -> Path:
    """Initialize settings, api_keys, social_accounts, and llm_calls tables in core.db."""
    return LocalSQLiteStorage(db_path=get_core_db_path(db_path)).init_db()


def save_agent_settings(
    agent: str,
    user_id: str,
    config: Dict[str, Any],
    db_path: Optional[Union[str, Path]] = None,
) -> None:
    """Save or update non-secret agent configuration for a user."""
    get_storage(db_path=db_path).save_agent_settings(agent, user_id, config)


def get_agent_settings(
    agent: str,
    user_id: str,
    db_path: Optional[Union[str, Path]] = None,
) -> Optional[Dict[str, Any]]:
    """Retrieve saved agent configuration for a user, or None if not set."""
    return get_storage(db_path=db_path).get_agent_settings(agent, user_id)


def delete_agent_settings(
    agent: str,
    user_id: str,
    db_path: Optional[Union[str, Path]] = None,
) -> bool:
    """Delete saved agent settings, reverting to defaults. Returns True if deleted."""
    return get_storage(db_path=db_path).delete_agent_settings(agent, user_id)


def list_agent_settings(
    user_id: str,
    db_path: Optional[Union[str, Path]] = None,
) -> Dict[str, Dict[str, Any]]:
    """List all saved agent configurations for a user."""
    return get_storage(db_path=db_path).list_agent_settings(user_id)


def save_api_key(
    key_name: str,
    user_id: str,
    ciphertext: str,
    last4: str,
    db_path: Optional[Union[str, Path]] = None,
) -> None:
    """Store encrypted API key ciphertext and last4 digits."""
    get_storage(db_path=db_path).save_api_key(key_name, user_id, ciphertext, last4)


def get_api_key_record(
    key_name: str,
    user_id: str,
    db_path: Optional[Union[str, Path]] = None,
) -> Optional[Dict[str, Any]]:
    """Retrieve the encrypted record (ciphertext, last4, updated_at) for an API key."""
    return get_storage(db_path=db_path).get_api_key_record(key_name, user_id)


def delete_api_key(
    key_name: str,
    user_id: str,
    db_path: Optional[Union[str, Path]] = None,
) -> bool:
    """Delete an API key from the database."""
    return get_storage(db_path=db_path).delete_api_key(key_name, user_id)


def list_api_keys(
    user_id: str,
    db_path: Optional[Union[str, Path]] = None,
) -> List[Dict[str, Any]]:
    """List all API keys for a user without returning ciphertext."""
    return get_storage(db_path=db_path).list_api_keys(user_id)


def save_social_account(
    platform: str,
    user_id: str,
    account_id: str,
    encrypted_token: str,
    expires_at: Optional[str] = None,
    metadata: Optional[Dict[str, Any]] = None,
    db_path: Optional[Union[str, Path]] = None,
) -> None:
    """Store encrypted social account credentials for a user and platform."""
    get_storage(db_path=db_path).save_social_account(
        platform=platform,
        user_id=user_id,
        account_id=account_id,
        encrypted_token=encrypted_token,
        expires_at=expires_at,
        metadata=metadata,
    )


def get_social_account_record(
    platform: str,
    user_id: str,
    db_path: Optional[Union[str, Path]] = None,
) -> Optional[Dict[str, Any]]:
    """Retrieve the encrypted social account record for a user and platform."""
    return get_storage(db_path=db_path).get_social_account_record(platform, user_id)


def delete_social_account(
    platform: str,
    user_id: str,
    db_path: Optional[Union[str, Path]] = None,
) -> bool:
    """Delete a social account record for a user and platform."""
    return get_storage(db_path=db_path).delete_social_account(platform, user_id)


def list_social_accounts(
    user_id: str,
    db_path: Optional[Union[str, Path]] = None,
) -> List[Dict[str, Any]]:
    """List social account metadata records for a user without returning encrypted_token."""
    return get_storage(db_path=db_path).list_social_accounts(user_id)
