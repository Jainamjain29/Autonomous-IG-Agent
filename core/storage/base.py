"""Abstract storage backend interface for multi-user persistence."""
from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

from core.contracts import RunSpec


class StorageBackend(ABC):
    """Unified persistence contract for settings, secrets, usage logs, and run state.

    Every method is scoped by `user_id` so the default local SQLite/folder backend
    can later be swapped for a hosted database (e.g., Supabase) without changing
    callers.
    """

    # ------------------------------------------------------------------
    # Settings
    # ------------------------------------------------------------------
    @abstractmethod
    def save_agent_settings(
        self,
        agent: str,
        user_id: str,
        config: Dict[str, Any],
    ) -> None:
        """Save or update non-secret agent configuration for a user."""

    @abstractmethod
    def get_agent_settings(
        self,
        agent: str,
        user_id: str,
    ) -> Optional[Dict[str, Any]]:
        """Retrieve saved agent configuration for a user, or None if unset."""

    @abstractmethod
    def delete_agent_settings(
        self,
        agent: str,
        user_id: str,
    ) -> bool:
        """Delete saved agent configuration for a user. Returns True if deleted."""

    @abstractmethod
    def list_agent_settings(
        self,
        user_id: str,
    ) -> Dict[str, Dict[str, Any]]:
        """List all saved agent configurations for a user keyed by agent name."""

    # ------------------------------------------------------------------
    # API Keys
    # ------------------------------------------------------------------
    @abstractmethod
    def save_api_key(
        self,
        key_name: str,
        user_id: str,
        ciphertext: str,
        last4: str,
    ) -> None:
        """Store encrypted API key ciphertext and masked last4 digits for a user."""

    @abstractmethod
    def get_api_key_record(
        self,
        key_name: str,
        user_id: str,
    ) -> Optional[Dict[str, Any]]:
        """Retrieve encrypted API key record (ciphertext, last4, updated_at)."""

    @abstractmethod
    def delete_api_key(
        self,
        key_name: str,
        user_id: str,
    ) -> bool:
        """Delete an API key record for a user. Returns True if deleted."""

    @abstractmethod
    def list_api_keys(
        self,
        user_id: str,
    ) -> List[Dict[str, Any]]:
        """List all API key metadata records for a user (never returning ciphertext)."""

    # ------------------------------------------------------------------
    # Social Accounts
    # ------------------------------------------------------------------
    @abstractmethod
    def save_social_account(
        self,
        platform: str,
        user_id: str,
        account_id: str,
        encrypted_token: str,
        expires_at: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Save or update an encrypted social account record for a user and platform."""

    @abstractmethod
    def get_social_account_record(
        self,
        platform: str,
        user_id: str,
    ) -> Optional[Dict[str, Any]]:
        """Retrieve encrypted social account record for a user and platform."""

    @abstractmethod
    def delete_social_account(
        self,
        platform: str,
        user_id: str,
    ) -> bool:
        """Delete a social account record for a user and platform. Returns True if deleted."""

    @abstractmethod
    def list_social_accounts(
        self,
        user_id: str,
    ) -> List[Dict[str, Any]]:
        """List social account metadata records for a user (never returning encrypted_token)."""

    # ------------------------------------------------------------------
    # Usage Logs (llm_calls)
    # ------------------------------------------------------------------
    @abstractmethod
    def log_llm_call(
        self,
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
        user_id: str = "local",
    ) -> None:
        """Log LLM usage metadata scoped by user_id. Supports nullable cost_usd."""

    @abstractmethod
    def list_llm_calls(
        self,
        user_id: str = "local",
        agent: Optional[str] = None,
        limit: int = 10,
        run_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """List recent LLM usage log records scoped by user_id."""

    # ------------------------------------------------------------------
    # Run Status
    # ------------------------------------------------------------------
    @abstractmethod
    def create_run(
        self,
        spec: RunSpec,
        base_dir: Optional[Union[str, Path]] = None,
    ) -> str:
        """Create a new workflow run and return its run_id."""

    @abstractmethod
    def load_run(
        self,
        run_id_or_dir: Union[str, Path],
        base_dir: Optional[Union[str, Path]] = None,
    ) -> Dict[str, Any]:
        """Load and return metadata for a run, defaulting missing user_id to 'local'."""

    @abstractmethod
    def save_run(
        self,
        run_dir: Union[str, Path],
        run_data: Dict[str, Any],
    ) -> None:
        """Atomically persist run metadata."""

    @abstractmethod
    def list_runs(
        self,
        base_dir: Optional[Union[str, Path]] = None,
        user_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """List runs sorted newest-first, optionally filtered by user_id."""

    @abstractmethod
    def update_stage_status(
        self,
        run_dir: Union[str, Path],
        stage: str,
        status: str,
        summary: str = "",
        error: Optional[str] = None,
        outputs: Optional[Dict[str, str]] = None,
    ) -> None:
        """Update the status of a specific stage for a run and record an event."""

    @abstractmethod
    def record_worker_start(
        self,
        run_dir: Union[str, Path],
        pid: Optional[int] = None,
    ) -> None:
        """Record active worker PID and initial heartbeat timestamp."""

    @abstractmethod
    def record_worker_heartbeat(
        self,
        run_dir: Union[str, Path],
    ) -> None:
        """Update worker heartbeat timestamp."""

    @abstractmethod
    def clear_worker(
        self,
        run_dir: Union[str, Path],
    ) -> None:
        """Clear active worker PID metadata when execution exits."""

    @abstractmethod
    def append_event(
        self,
        run_dir: Union[str, Path],
        event_type: str,
        data: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Append a structured event record to the run's event journal."""
