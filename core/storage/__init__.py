"""Swappable storage layer for Autonomous IG Agent."""
from __future__ import annotations

from pathlib import Path
from typing import Optional, Union

from core.storage.base import StorageBackend
from core.storage.sqlite_local import LocalSQLiteStorage
from core.storage.supabase_rest import SupabaseRESTStorage

_default_storage: Optional[StorageBackend] = None


def set_default_storage(backend: Optional[StorageBackend]) -> None:
    """Set or reset (when None) the process-wide default StorageBackend."""
    global _default_storage
    _default_storage = backend


def get_storage(
    db_path: Optional[Union[str, Path]] = None,
    base_dir: Optional[Union[str, Path]] = None,
) -> StorageBackend:
    """Return the active StorageBackend, or a LocalSQLiteStorage override if paths are given."""
    if db_path is not None or base_dir is not None:
        return LocalSQLiteStorage(db_path=db_path, base_dir=base_dir)
    if _default_storage is not None:
        return _default_storage
    return LocalSQLiteStorage()


__all__ = [
    "StorageBackend",
    "LocalSQLiteStorage",
    "SupabaseRESTStorage",
    "get_storage",
    "set_default_storage",
]
