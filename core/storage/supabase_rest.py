"""Supabase PostgREST + Storage implementation of StorageBackend using plain requests."""
from __future__ import annotations

import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union
from urllib.parse import quote

import requests

from core.contracts import RunSpec
from core.storage.base import StorageBackend

DEFAULT_STAGES = ["content", "video_gen", "sync_merge", "qc", "posting"]

_ENV_KEY_TO_PROVIDER: Dict[str, str] = {
    "GEMINI_API_KEY": "gemini",
    "OPENAI_API_KEY": "openai",
    "DEEPSEEK_API_KEY": "deepseek",
    "ANTHROPIC_API_KEY": "claude",
    "CLAUDE_API_KEY": "claude",
    "GROQ_API_KEY": "groq",
    "CUSTOM_API_KEY": "custom",
}

_PROVIDER_TO_ENV_KEY: Dict[str, str] = {
    "gemini": "GEMINI_API_KEY",
    "openai": "OPENAI_API_KEY",
    "deepseek": "DEEPSEEK_API_KEY",
    "claude": "ANTHROPIC_API_KEY",
    "groq": "GROQ_API_KEY",
    "custom": "CUSTOM_API_KEY",
}

_SAFE_COLUMN_RE = re.compile(r"^[a-z_][a-z0-9_]*$")
_LIST_PAGE_SIZE = 1000
_MAX_STORAGE_DEPTH = 16


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_key_name(key_name: str) -> Tuple[str, str]:
    """Map an API key name (env style or 'agent:provider') to (provider, agent)."""
    raw = (key_name or "").strip()
    if not raw:
        raise ValueError("API key_name must be non-empty.")
    if ":" in raw:
        agent_part, provider_part = raw.split(":", 1)
        provider = provider_part.strip().lower()
        if provider == "anthropic":
            provider = "claude"
        return provider, agent_part.strip().lower()
    upper = raw.upper()
    if upper in _ENV_KEY_TO_PROVIDER:
        return _ENV_KEY_TO_PROVIDER[upper], ""
    stem = upper[:-8] if upper.endswith("_API_KEY") else upper
    provider = stem.lower()
    if provider == "anthropic":
        provider = "claude"
    return provider, ""


def _format_key_name(provider: str, agent: Optional[str]) -> str:
    """Format a (provider, agent) pair back into a storage key_name."""
    prov = (provider or "").strip().lower()
    ag = (agent or "").strip()
    if ag:
        return f"{ag}:{prov}"
    return _PROVIDER_TO_ENV_KEY.get(prov, f"{prov.upper()}_API_KEY")


def _extract_run_id(run_id_or_dir: Union[str, Path]) -> str:
    raw = str(run_id_or_dir).strip()
    if "/" in raw or "\\" in raw:
        return Path(raw).name
    return raw


def _validate_storage_target(bucket: str, path: str) -> Tuple[str, str]:
    """Validate bucket name and object path, preventing traversal."""
    clean_bucket = (bucket or "").strip()
    if not clean_bucket or "/" in clean_bucket or "\\" in clean_bucket or ".." in clean_bucket:
        raise ValueError("Invalid storage bucket name.")
    clean_path = (path or "").replace("\\", "/").lstrip("/")
    if not clean_path:
        raise ValueError("Storage object path must be non-empty.")
    segments = clean_path.split("/")
    if any(seg in ("", "..") for seg in segments):
        raise ValueError("Invalid storage object path.")
    return clean_bucket, clean_path


def _row_to_agent_settings(row: Dict[str, Any]) -> Dict[str, Any]:
    """Convert an agent_settings row to the dict shape expected by get_effective_config."""
    cfg: Dict[str, Any] = {
        "provider": row.get("provider") or "",
        "model": row.get("model") or "",
    }
    if row.get("base_url"):
        cfg["base_url"] = row["base_url"]
    backup_provider = row.get("backup_provider")
    backup_model = row.get("backup_model") or ""
    if backup_provider or backup_model:
        backup: Dict[str, Any] = {}
        if backup_provider:
            backup["provider"] = backup_provider
        if backup_model:
            backup["model"] = backup_model
        cfg["backup"] = backup
    return cfg


def _normalize_run_row(row: Dict[str, Any]) -> Dict[str, Any]:
    """Return a run dict preserving DB columns and LocalSQLiteStorage compatibility keys."""
    data = dict(row)
    run_id = data.get("id") or data.get("run_id")
    if run_id is not None:
        data["id"] = str(run_id)
        data["run_id"] = str(run_id)
    if "user_id" not in data or not data.get("user_id"):
        data["user_id"] = "local"
    if not isinstance(data.get("stages"), dict):
        data["stages"] = {stage: {"status": "pending"} for stage in DEFAULT_STAGES}
    if not isinstance(data.get("spec"), dict):
        data["spec"] = {
            "user_id": data["user_id"],
            "mode": data.get("mode", "topic"),
            "topic": data.get("topic", ""),
            "script": data.get("script", ""),
            "character_description": data.get("character_description", ""),
            "platforms": data.get("platforms", ["instagram"]),
            "video_engine": data.get("video_engine", "ai_code"),
            "voice": data.get("voice", "en-IN-PrabhatNeural"),
        }
    return data


def _map_run_mode(raw_mode: Optional[str]) -> str:
    mode = (raw_mode or "topic").strip().lower()
    if mode in ("topic", "script", "character", "video"):
        return mode
    if mode == "generate":
        return "topic"
    if mode == "paste":
        return "script"
    return "topic"


class SupabaseRESTError(RuntimeError):
    """Raised when a Supabase PostgREST or Storage request fails."""

    def __init__(self, message: str, status_code: Optional[int] = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class SupabaseRESTStorage(StorageBackend):
    """StorageBackend backed by Supabase PostgREST (/rest/v1) and Storage (/storage/v1)."""

    def __init__(
        self,
        supabase_url: str,
        secret_key: str,
        timeout_s: int = 30,
        session: Optional[requests.Session] = None,
    ) -> None:
        cleaned_url = (supabase_url or "").strip().rstrip("/")
        cleaned_key = (secret_key or "").strip()
        if not cleaned_url:
            raise ValueError("supabase_url must be non-empty.")
        if not cleaned_key:
            raise ValueError("secret_key must be non-empty.")
        self.supabase_url = cleaned_url
        self._secret_key = cleaned_key
        self.timeout_s = int(timeout_s)
        self.session = session if session is not None else requests.Session()

    def __repr__(self) -> str:
        return f"SupabaseRESTStorage(supabase_url={self.supabase_url!r}, timeout_s={self.timeout_s})"

    # ------------------------------------------------------------------
    # Internal HTTP & redaction helpers
    # ------------------------------------------------------------------
    def _redact(self, text: Any) -> str:
        if text is None:
            return ""
        raw = str(text)
        sanitized = raw.replace(self._secret_key, "***REDACTED***")
        try:
            from core.llm.providers import redact_secrets

            sanitized = redact_secrets(sanitized, (self._secret_key,))
        except Exception:
            pass
        return sanitized

    def _auth_headers(self, extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        headers = {
            "apikey": self._secret_key,
            "Authorization": f"Bearer {self._secret_key}",
        }
        if extra:
            headers.update(extra)
        return headers

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: Optional[Dict[str, Any]] = None,
        json_body: Any = None,
        data: Any = None,
        headers: Optional[Dict[str, str]] = None,
        accept_not_found: bool = False,
        expected_statuses: Tuple[int, ...] = (200, 201, 204),
    ) -> requests.Response:
        url = f"{self.supabase_url}/{path.lstrip('/')}"
        req_headers = self._auth_headers(headers)
        try:
            resp = self.session.request(
                method,
                url,
                params=params,
                json=json_body,
                data=data,
                headers=req_headers,
                timeout=self.timeout_s,
            )
        except Exception as exc:
            raise SupabaseRESTError(
                self._redact(f"Supabase request failed ({method} {path}): {exc}")
            ) from None

        status = getattr(resp, "status_code", 0)
        if accept_not_found and status == 404:
            return resp
        if status not in expected_statuses:
            body_text = getattr(resp, "text", "") or ""
            snippet = str(body_text).strip()[:300]
            detail = f": {snippet}" if snippet else ""
            raise SupabaseRESTError(
                self._redact(f"Supabase HTTP {status} ({method} {path}){detail}"),
                status_code=status,
            )
        return resp

    def _parse_json(self, resp: requests.Response, context: str) -> Any:
        if getattr(resp, "status_code", 0) == 204:
            return None
        try:
            return resp.json()
        except Exception as exc:
            text = getattr(resp, "text", None)
            if isinstance(text, str) and not text.strip():
                return None
            raise SupabaseRESTError(
                self._redact(f"Invalid JSON from Supabase ({context}): {exc}")
            ) from None

    # ------------------------------------------------------------------
    # Settings (agent_settings)
    # ------------------------------------------------------------------
    def save_agent_settings(
        self,
        agent: str,
        user_id: str,
        config: Dict[str, Any],
    ) -> None:
        from core.llm.provider_catalog import resolve_provider_choice

        raw_provider = config.get("provider") or "gemini"
        base_url = config.get("base_url") or None
        provider = resolve_provider_choice(raw_provider, base_url=base_url)

        backup_cfg = config.get("backup") if isinstance(config.get("backup"), dict) else {}
        raw_backup_provider = backup_cfg.get("provider") or config.get("backup_provider")
        backup_base_url = backup_cfg.get("base_url") or config.get("backup_base_url")
        backup_provider = (
            resolve_provider_choice(raw_backup_provider, base_url=backup_base_url)
            if raw_backup_provider
            else None
        )
        backup_model = (
            backup_cfg.get("model") if "model" in backup_cfg else config.get("backup_model")
        )

        payload: Dict[str, Any] = {
            "user_id": user_id,
            "agent": agent,
            "provider": provider,
            "model": str(config.get("model") or ""),
            "backup_provider": backup_provider,
            "backup_model": str(backup_model or ""),
            "base_url": str(base_url or ""),
            "updated_at": _now_iso(),
        }
        self._request(
            "POST",
            "/rest/v1/agent_settings",
            params={"on_conflict": "user_id,agent"},
            json_body=payload,
            headers={"Prefer": "resolution=merge-duplicates,return=minimal"},
        )

    def get_agent_settings(
        self,
        agent: str,
        user_id: str,
    ) -> Optional[Dict[str, Any]]:
        resp = self._request(
            "GET",
            "/rest/v1/agent_settings",
            params={
                "user_id": f"eq.{user_id}",
                "agent": f"eq.{agent}",
                "select": "user_id,agent,provider,model,backup_provider,backup_model,base_url,updated_at",
                "limit": "1",
            },
        )
        rows = self._parse_json(resp, "get_agent_settings") or []
        if not rows:
            return None
        return _row_to_agent_settings(rows[0])

    def delete_agent_settings(
        self,
        agent: str,
        user_id: str,
    ) -> bool:
        resp = self._request(
            "DELETE",
            "/rest/v1/agent_settings",
            params={
                "user_id": f"eq.{user_id}",
                "agent": f"eq.{agent}",
            },
            headers={"Prefer": "return=representation"},
        )
        rows = self._parse_json(resp, "delete_agent_settings")
        return bool(rows)

    def list_agent_settings(
        self,
        user_id: str,
    ) -> Dict[str, Dict[str, Any]]:
        resp = self._request(
            "GET",
            "/rest/v1/agent_settings",
            params={
                "user_id": f"eq.{user_id}",
                "select": "user_id,agent,provider,model,backup_provider,backup_model,base_url,updated_at",
            },
        )
        rows = self._parse_json(resp, "list_agent_settings") or []
        return {
            str(row["agent"]): _row_to_agent_settings(row)
            for row in rows
            if isinstance(row, dict) and row.get("agent")
        }

    # ------------------------------------------------------------------
    # API Keys (api_keys)
    # ------------------------------------------------------------------
    def _api_key_filter_params(self, user_id: str, provider: str, agent: str) -> Dict[str, Any]:
        params: Dict[str, Any] = {
            "user_id": f"eq.{user_id}",
            "provider": f"eq.{provider}",
        }
        if agent:
            params["agent"] = f"eq.{agent}"
        else:
            params["agent"] = "is.null"
        return params

    def save_api_key(
        self,
        key_name: str,
        user_id: str,
        ciphertext: str,
        last4: str,
        base_url: Optional[str] = None,
    ) -> None:
        provider, agent = _parse_key_name(key_name)
        db_agent: Optional[str] = agent or None
        payload: Dict[str, Any] = {
            "user_id": user_id,
            "provider": provider,
            "agent": db_agent,
            "ciphertext": ciphertext,
            "last4": last4,
            "base_url": str(base_url or ""),
            "updated_at": _now_iso(),
        }
        # api_keys uses partial unique indexes (WHERE agent IS NULL / IS NOT NULL),
        # so check existing row and PATCH or POST rather than relying on on_conflict.
        filter_params = self._api_key_filter_params(user_id, provider, agent)
        lookup_resp = self._request(
            "GET",
            "/rest/v1/api_keys",
            params={**filter_params, "select": "id", "limit": "1"},
        )
        existing = self._parse_json(lookup_resp, "save_api_key.lookup") or []
        if existing and isinstance(existing[0], dict) and existing[0].get("id"):
            patch_body = {k: v for k, v in payload.items() if k != "user_id"}
            self._request(
                "PATCH",
                "/rest/v1/api_keys",
                params={"id": f"eq.{existing[0]['id']}"},
                json_body=patch_body,
                headers={"Prefer": "return=minimal"},
            )
            return
        self._request(
            "POST",
            "/rest/v1/api_keys",
            json_body=payload,
            headers={"Prefer": "return=minimal"},
        )

    def get_api_key_record(
        self,
        key_name: str,
        user_id: str,
    ) -> Optional[Dict[str, Any]]:
        provider, agent = _parse_key_name(key_name)
        params = {
            **self._api_key_filter_params(user_id, provider, agent),
            "select": "provider,agent,ciphertext,last4,base_url,updated_at",
            "limit": "1",
        }
        resp = self._request("GET", "/rest/v1/api_keys", params=params)
        rows = self._parse_json(resp, "get_api_key_record") or []
        if not rows:
            return None
        row = rows[0]
        return {
            "ciphertext": row.get("ciphertext", ""),
            "last4": row.get("last4", ""),
            "updated_at": row.get("updated_at"),
            "provider": row.get("provider", provider),
            "agent": row.get("agent") or "",
            "base_url": row.get("base_url") or "",
        }

    def delete_api_key(
        self,
        key_name: str,
        user_id: str,
    ) -> bool:
        provider, agent = _parse_key_name(key_name)
        params = self._api_key_filter_params(user_id, provider, agent)
        resp = self._request(
            "DELETE",
            "/rest/v1/api_keys",
            params=params,
            headers={"Prefer": "return=representation"},
        )
        rows = self._parse_json(resp, "delete_api_key")
        return bool(rows)

    def list_api_keys(
        self,
        user_id: str,
    ) -> List[Dict[str, Any]]:
        resp = self._request(
            "GET",
            "/rest/v1/api_keys",
            params={
                "user_id": f"eq.{user_id}",
                # Never request ciphertext when listing metadata.
                "select": "provider,agent,last4,base_url,updated_at",
                "order": "provider.asc,agent.asc",
            },
        )
        rows = self._parse_json(resp, "list_api_keys") or []
        results: List[Dict[str, Any]] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            prov = row.get("provider", "")
            ag = row.get("agent") or ""
            results.append(
                {
                    "key_name": _format_key_name(prov, ag),
                    "provider": prov,
                    "agent": ag,
                    "last4": row.get("last4", ""),
                    "base_url": row.get("base_url"),
                    "updated_at": row.get("updated_at"),
                }
            )
        return results

    # ------------------------------------------------------------------
    # Social Accounts (not yet migrated to Supabase schema)
    # ------------------------------------------------------------------
    def save_social_account(
        self,
        platform: str,
        user_id: str,
        account_id: str,
        encrypted_token: str,
        expires_at: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Social accounts table is not yet migrated to Supabase."""
        raise NotImplementedError(
            "Instagram/YouTube OAuth social accounts are not migrated to Supabase yet."
        )

    def get_social_account_record(
        self,
        platform: str,
        user_id: str,
    ) -> Optional[Dict[str, Any]]:
        """Instagram/YouTube OAuth accounts aren't migrated to Supabase yet; always returns None."""
        return None

    def delete_social_account(
        self,
        platform: str,
        user_id: str,
    ) -> bool:
        """Instagram/YouTube OAuth accounts aren't migrated to Supabase yet; always returns False."""
        return False

    def list_social_accounts(
        self,
        user_id: str,
    ) -> List[Dict[str, Any]]:
        """Instagram/YouTube OAuth accounts aren't migrated to Supabase yet; always returns []."""
        return []

    # ------------------------------------------------------------------
    # Usage Logs (llm_usage)
    # ------------------------------------------------------------------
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
        safe_error = self._redact(error) if error is not None else ""
        payload: Dict[str, Any] = {
            "user_id": user_id,
            "run_id": run_id,
            "agent": agent,
            "provider": provider,
            "model": model,
            "tokens_in": int(tokens_in),
            "tokens_out": int(tokens_out),
            "cost_usd": None if cost_usd is None else float(cost_usd),
            "latency_ms": int(latency_ms),
            "success": bool(success),
            "backup_used": bool(backup_used),
            "error": safe_error,
        }
        self._request(
            "POST",
            "/rest/v1/llm_usage",
            json_body=payload,
            headers={"Prefer": "return=minimal"},
        )

    def list_llm_calls(
        self,
        user_id: str = "local",
        agent: Optional[str] = None,
        limit: int = 10,
        run_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        params: Dict[str, Any] = {
            "user_id": f"eq.{user_id}",
            "order": "created_at.desc",
            "limit": str(int(limit)),
        }
        if agent is not None:
            params["agent"] = f"eq.{agent}"
        if run_id is not None:
            params["run_id"] = f"eq.{run_id}"

        resp = self._request("GET", "/rest/v1/llm_usage", params=params)
        rows = self._parse_json(resp, "list_llm_calls") or []
        return [
            {
                "id": row.get("id"),
                "ts": row.get("ts") or row.get("created_at"),
                "run_id": row.get("run_id"),
                "agent": row.get("agent"),
                "provider": row.get("provider"),
                "model": row.get("model"),
                "tokens_in": row.get("tokens_in", 0),
                "tokens_out": row.get("tokens_out", 0),
                "cost_usd": row.get("cost_usd"),
                "latency_ms": row.get("latency_ms", 0),
                "success": bool(row.get("success", False)),
                "backup_used": bool(row.get("backup_used", False)),
                "error": row.get("error"),
                "user_id": row.get("user_id", user_id),
            }
            for row in rows
            if isinstance(row, dict)
        ]

    # ------------------------------------------------------------------
    # Run Status (runs)
    # ------------------------------------------------------------------
    def create_run(
        self,
        spec: RunSpec,
        base_dir: Optional[Union[str, Path]] = None,
    ) -> str:
        spec_dict = spec.to_dict()
        owner = (getattr(spec, "user_id", None) or spec_dict.get("user_id") or "local").strip() or "local"
        payload: Dict[str, Any] = {
            "user_id": owner,
            "mode": _map_run_mode(spec_dict.get("mode")),
            "topic": str(spec_dict.get("topic") or ""),
            "script": str(spec_dict.get("script") or ""),
            "character_description": str(spec_dict.get("character_description") or ""),
            "platforms": list(spec_dict.get("platforms") or ["instagram"]),
            "video_engine": str(spec_dict.get("video_engine") or "ai_code"),
            "voice": str(spec_dict.get("voice") or "en-IN-PrabhatNeural"),
            "status": "CREATED",
        }
        resp = self._request(
            "POST",
            "/rest/v1/runs",
            json_body=payload,
            headers={"Prefer": "return=representation"},
        )
        rows = self._parse_json(resp, "create_run") or []
        if not rows or not isinstance(rows[0], dict):
            raise SupabaseRESTError("Supabase create_run did not return the created run row.")
        run_id = rows[0].get("id") or rows[0].get("run_id")
        if not run_id:
            raise SupabaseRESTError("Supabase create_run returned a row without an id.")
        return str(run_id)

    def load_run(
        self,
        run_id_or_dir: Union[str, Path],
        base_dir: Optional[Union[str, Path]] = None,
    ) -> Dict[str, Any]:
        run_id = _extract_run_id(run_id_or_dir)
        row = self.get_run_by_id(run_id)
        if row is None:
            raise FileNotFoundError(f"Run '{run_id}' not found in Supabase.")
        return row

    def save_run(
        self,
        run_dir: Union[str, Path],
        run_data: Dict[str, Any],
    ) -> None:
        run_id = str(run_data.get("id") or run_data.get("run_id") or _extract_run_id(run_dir))
        patch = {
            k: v
            for k, v in run_data.items()
            if k not in ("id", "run_id", "created_at", "spec")
        }
        patch["updated_at"] = _now_iso()
        self.patch_run(run_id, patch)

    def list_runs(
        self,
        base_dir: Optional[Union[str, Path]] = None,
        user_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        params: Dict[str, Any] = {"order": "created_at.desc"}
        if user_id is not None:
            params["user_id"] = f"eq.{user_id}"
        resp = self._request("GET", "/rest/v1/runs", params=params)
        rows = self._parse_json(resp, "list_runs") or []
        return [_normalize_run_row(row) for row in rows if isinstance(row, dict)]

    def update_stage_status(
        self,
        run_dir: Union[str, Path],
        stage: str,
        status: str,
        summary: str = "",
        error: Optional[str] = None,
        outputs: Optional[Dict[str, str]] = None,
    ) -> None:
        run_id = _extract_run_id(run_dir)
        data = self.load_run(run_id)
        stages = dict(data.get("stages") or {})
        stage_entry = dict(stages.get(stage) or {})
        stage_entry["status"] = status
        if summary:
            stage_entry["summary"] = summary
        if error is not None:
            if error:
                stage_entry["error"] = self._redact(error)
            else:
                stage_entry.pop("error", None)
        if outputs:
            stage_entry["outputs"] = outputs
        now = _now_iso()
        stage_entry["updated_at"] = now
        stages[stage] = stage_entry
        self.patch_run(run_id, {"stages": stages, "heartbeat_at": now, "updated_at": now})

    def record_worker_start(
        self,
        run_dir: Union[str, Path],
        pid: Optional[int] = None,
    ) -> None:
        run_id = _extract_run_id(run_dir)
        now = _now_iso()
        self.patch_run(
            run_id,
            {
                "worker_pid": os.getpid() if pid is None else pid,
                "worker_started_at": now,
                "heartbeat_at": now,
                "updated_at": now,
            },
        )

    def record_worker_heartbeat(
        self,
        run_dir: Union[str, Path],
    ) -> None:
        run_id = _extract_run_id(run_dir)
        now = _now_iso()
        self.patch_run(run_id, {"heartbeat_at": now, "updated_at": now})

    def clear_worker(
        self,
        run_dir: Union[str, Path],
    ) -> None:
        run_id = _extract_run_id(run_dir)
        now = _now_iso()
        self.patch_run(run_id, {"worker_pid": None, "heartbeat_at": now, "updated_at": now})

    def append_event(
        self,
        run_dir: Union[str, Path],
        event_type: str,
        data: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Lightweight event hook: updates heartbeat without failing if events aren't in Postgres."""
        run_id = _extract_run_id(run_dir)
        if not run_id:
            return
        try:
            self.patch_run(run_id, {"heartbeat_at": _now_iso()})
        except SupabaseRESTError:
            pass

    # ------------------------------------------------------------------
    # Worker helpers (jobs, runs, characters, retention)
    # ------------------------------------------------------------------
    def claim_job(self, job_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """Atomically claim a queued job via the claim_job RPC."""
        payload: Dict[str, Any] = {"p_job_id": job_id} if job_id is not None else {}
        resp = self._request("POST", "/rest/v1/rpc/claim_job", json_body=payload)
        result = self._parse_json(resp, "claim_job")
        if result is None:
            return None
        if isinstance(result, list):
            if not result or not isinstance(result[0], dict):
                return None
            return result[0] if result[0] else None
        if isinstance(result, dict):
            if not result:
                return None
            if "id" in result and result["id"] is None:
                return None
            return result
        return None

    def get_job(self, job_id: str) -> Optional[Dict[str, Any]]:
        """Fetch a single job row by id, or None if not found."""
        resp = self._request(
            "GET",
            "/rest/v1/jobs",
            params={"id": f"eq.{job_id}", "limit": "1"},
        )
        rows = self._parse_json(resp, "get_job") or []
        return rows[0] if rows else None

    def update_job(self, job_id: str, patch: Dict[str, Any]) -> Dict[str, Any]:
        """Patch a job row and return the updated representation."""
        body = dict(patch)
        body.setdefault("updated_at", _now_iso())
        resp = self._request(
            "PATCH",
            "/rest/v1/jobs",
            params={"id": f"eq.{job_id}"},
            json_body=body,
            headers={"Prefer": "return=representation"},
        )
        rows = self._parse_json(resp, "update_job") or []
        return rows[0] if isinstance(rows, list) and rows else {}

    def _format_not_in_filter(self, excluded_statuses: Sequence[str]) -> str:
        statuses = [str(s).strip() for s in excluded_statuses if str(s).strip()]
        if not statuses:
            raise ValueError("excluded_statuses must contain at least one non-empty status.")
        for status in statuses:
            if not re.fullmatch(r"[A-Za-z0-9_.-]+", status):
                raise ValueError(f"Invalid status filter value: {status!r}")
        return f"not.in.({','.join(statuses)})"

    def update_job_if_not_status(
        self,
        job_id: str,
        excluded_statuses: Sequence[str],
        patch: Dict[str, Any],
    ) -> Optional[Dict[str, Any]]:
        """Conditionally patch a job row if its status is not in excluded_statuses."""
        body = dict(patch)
        body.setdefault("updated_at", _now_iso())
        resp = self._request(
            "PATCH",
            "/rest/v1/jobs",
            params={
                "id": f"eq.{job_id}",
                "status": self._format_not_in_filter(excluded_statuses),
            },
            json_body=body,
            headers={"Prefer": "return=representation"},
        )
        rows = self._parse_json(resp, "update_job_if_not_status") or []
        if isinstance(rows, list) and rows and isinstance(rows[0], dict):
            return rows[0]
        return None

    def patch_run(self, run_id: str, patch: Dict[str, Any]) -> Dict[str, Any]:
        """Patch a run row by id and return the updated representation."""
        body = dict(patch)
        body.setdefault("updated_at", _now_iso())
        resp = self._request(
            "PATCH",
            "/rest/v1/runs",
            params={"id": f"eq.{run_id}"},
            json_body=body,
            headers={"Prefer": "return=representation"},
        )
        rows = self._parse_json(resp, "patch_run") or []
        return _normalize_run_row(rows[0]) if isinstance(rows, list) and rows else {}

    def patch_run_if_not_status(
        self,
        run_id: str,
        excluded_statuses: Sequence[str],
        patch: Dict[str, Any],
    ) -> Optional[Dict[str, Any]]:
        """Conditionally patch a run row if its status is not in excluded_statuses."""
        body = dict(patch)
        body.setdefault("updated_at", _now_iso())
        resp = self._request(
            "PATCH",
            "/rest/v1/runs",
            params={
                "id": f"eq.{run_id}",
                "status": self._format_not_in_filter(excluded_statuses),
            },
            json_body=body,
            headers={"Prefer": "return=representation"},
        )
        rows = self._parse_json(resp, "patch_run_if_not_status") or []
        if isinstance(rows, list) and rows and isinstance(rows[0], dict):
            return _normalize_run_row(rows[0])
        return None

    def get_run_by_id(self, run_id: str) -> Optional[Dict[str, Any]]:
        """Fetch a run row by id, or None if not found."""
        resp = self._request(
            "GET",
            "/rest/v1/runs",
            params={"id": f"eq.{run_id}", "limit": "1"},
        )
        rows = self._parse_json(resp, "get_run_by_id") or []
        if not rows or not isinstance(rows[0], dict):
            return None
        return _normalize_run_row(rows[0])

    def get_run_characters(self, run_id: str) -> List[Dict[str, Any]]:
        """Load characters linked to a run along with their ordered character_images."""
        links_resp = self._request(
            "GET",
            "/rest/v1/run_characters",
            params={
                "run_id": f"eq.{run_id}",
                "select": "character_id,sort_order",
                "order": "sort_order.asc",
            },
        )
        links = self._parse_json(links_resp, "get_run_characters.links") or []
        char_ids = [
            str(link["character_id"])
            for link in links
            if isinstance(link, dict) and link.get("character_id")
        ]
        if not char_ids:
            return []

        ids_csv = ",".join(char_ids)
        chars_resp = self._request(
            "GET",
            "/rest/v1/characters",
            params={"id": f"in.({ids_csv})"},
        )
        char_rows = self._parse_json(chars_resp, "get_run_characters.characters") or []
        chars_by_id = {
            str(row["id"]): dict(row)
            for row in char_rows
            if isinstance(row, dict) and row.get("id")
        }

        imgs_resp = self._request(
            "GET",
            "/rest/v1/character_images",
            params={
                "character_id": f"in.({ids_csv})",
                "order": "sort_order.asc,created_at.asc",
            },
        )
        img_rows = self._parse_json(imgs_resp, "get_run_characters.images") or []
        imgs_by_char: Dict[str, List[Dict[str, Any]]] = {}
        for img in img_rows:
            if not isinstance(img, dict):
                continue
            cid = str(img.get("character_id") or "")
            if cid:
                imgs_by_char.setdefault(cid, []).append(img)

        result: List[Dict[str, Any]] = []
        for cid in char_ids:
            char_entry = chars_by_id.get(cid)
            if char_entry is None:
                continue
            char_entry["images"] = imgs_by_char.get(cid, [])
            result.append(char_entry)
        return result

    def list_expired_runs(self, field: str, cutoff_iso: str) -> List[Dict[str, Any]]:
        """List runs whose timestamp column `field` is strictly older than `cutoff_iso`."""
        clean_field = (field or "").strip()
        if not _SAFE_COLUMN_RE.match(clean_field):
            raise ValueError(f"Invalid column name for expiration query: {field!r}")
        resp = self._request(
            "GET",
            "/rest/v1/runs",
            params={
                clean_field: f"lt.{cutoff_iso}",
                "order": f"{clean_field}.asc",
            },
        )
        rows = self._parse_json(resp, "list_expired_runs") or []
        return [_normalize_run_row(row) for row in rows if isinstance(row, dict)]

    # ------------------------------------------------------------------
    # Supabase Storage helpers
    # ------------------------------------------------------------------
    def download_object(self, bucket: str, path: str, dest: Union[str, Path]) -> Path:
        """Download a Storage object to `dest` and return the destination Path."""
        clean_bucket, clean_path = _validate_storage_target(bucket, path)
        encoded = quote(clean_path, safe="/")
        resp = self._request(
            "GET",
            f"/storage/v1/object/{clean_bucket}/{encoded}",
            expected_statuses=(200,),
        )
        dest_path = Path(dest)
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        dest_path.write_bytes(resp.content)
        return dest_path

    def upload_object(
        self,
        bucket: str,
        path: str,
        src: Union[str, Path],
        content_type: str,
        upsert: bool = True,
    ) -> str:
        """Upload a local file to Supabase Storage and return its object path."""
        clean_bucket, clean_path = _validate_storage_target(bucket, path)
        src_path = Path(src)
        if not src_path.is_file():
            raise FileNotFoundError(f"Source file for upload not found: {src_path}")
        payload = src_path.read_bytes()
        encoded = quote(clean_path, safe="/")
        self._request(
            "POST",
            f"/storage/v1/object/{clean_bucket}/{encoded}",
            data=payload,
            headers={
                "Content-Type": content_type,
                "x-upsert": "true" if upsert else "false",
            },
            expected_statuses=(200, 201),
        )
        return clean_path

    def delete_object(self, bucket: str, path: str) -> bool:
        """Delete a Storage object. Returns True if deleted, False if not found."""
        clean_bucket, clean_path = _validate_storage_target(bucket, path)
        encoded = quote(clean_path, safe="/")
        resp = self._request(
            "DELETE",
            f"/storage/v1/object/{clean_bucket}/{encoded}",
            accept_not_found=True,
            expected_statuses=(200, 204),
        )
        return getattr(resp, "status_code", 0) in (200, 204)

    def list_objects(self, bucket: str, prefix: str = "") -> List[Dict[str, Any]]:
        """List objects in a Storage bucket under `prefix` (paginated)."""
        clean_bucket = (bucket or "").strip()
        if not clean_bucket or "/" in clean_bucket or "\\" in clean_bucket or ".." in clean_bucket:
            raise ValueError("Invalid storage bucket name.")
        clean_prefix = (prefix or "").replace("\\", "/").strip("/")

        results: List[Dict[str, Any]] = []
        offset = 0
        while True:
            resp = self._request(
                "POST",
                f"/storage/v1/object/list/{clean_bucket}",
                json_body={
                    "prefix": clean_prefix,
                    "limit": _LIST_PAGE_SIZE,
                    "offset": offset,
                },
                expected_statuses=(200,),
            )
            page = self._parse_json(resp, "list_objects") or []
            if not isinstance(page, list) or not page:
                break
            results.extend(item for item in page if isinstance(item, dict))
            if len(page) < _LIST_PAGE_SIZE:
                break
            offset += _LIST_PAGE_SIZE
        return results

    def get_bucket_usage_bytes(self, bucket: str) -> int:
        """Recursively sum object byte sizes in a Storage bucket."""
        total = 0

        def _walk(prefix: str, depth: int) -> None:
            nonlocal total
            if depth > _MAX_STORAGE_DEPTH:
                return
            for entry in self.list_objects(bucket, prefix=prefix):
                name = str(entry.get("name") or "").strip("/")
                if not name:
                    continue
                meta = entry.get("metadata")
                if entry.get("id") is None or not isinstance(meta, dict):
                    sub_prefix = f"{prefix}/{name}" if prefix else name
                    _walk(sub_prefix, depth + 1)
                else:
                    size_val = meta.get("size")
                    if size_val is not None:
                        total += int(size_val)

        _walk("", 0)
        return total

    # ------------------------------------------------------------------
    # Publishing, social accounts, signed URLs & insights metrics
    # ------------------------------------------------------------------
    def create_signed_url(self, bucket: str, path: str, expires_in: int = 900) -> str:
        """Create a short-lived signed download URL for a private Storage object."""
        clean_bucket, clean_path = _validate_storage_target(bucket, path)
        encoded = quote(clean_path, safe="/")
        resp = self._request(
            "POST",
            f"/storage/v1/object/sign/{clean_bucket}/{encoded}",
            json_body={"expiresIn": int(expires_in)},
            expected_statuses=(200,),
        )
        data = self._parse_json(resp, "create_signed_url") or {}
        rel = str(data.get("signedURL") or data.get("signedUrl") or "").strip()
        if not rel:
            raise SupabaseRESTError("Storage signed URL response was empty.")
        if rel.startswith("http://") or rel.startswith("https://"):
            return rel
        if not rel.startswith("/storage/v1"):
            rel = "/storage/v1" + (rel if rel.startswith("/") else f"/{rel}")
        return f"{self.supabase_url}{rel}"

    def get_social_account_row(self, user_id: str, platform: str) -> Optional[Dict[str, Any]]:
        """Fetch a user's social_accounts row (including encrypted tokens, service_role)."""
        resp = self._request(
            "GET",
            "/rest/v1/social_accounts",
            params={
                "user_id": f"eq.{user_id}",
                "platform": f"eq.{platform}",
                "select": "*",
                "limit": "1",
            },
            expected_statuses=(200,),
        )
        rows = self._parse_json(resp, "get_social_account_row") or []
        return rows[0] if isinstance(rows, list) and rows else None

    def list_connected_social_accounts(self, platform: Optional[str] = None) -> List[Dict[str, Any]]:
        """List non-disconnected social_accounts rows (service_role only)."""
        params: Dict[str, str] = {
            "select": "*",
            "status": "eq.connected",
        }
        if platform:
            params["platform"] = f"eq.{platform}"
        resp = self._request(
            "GET",
            "/rest/v1/social_accounts",
            params=params,
            expected_statuses=(200,),
        )
        rows = self._parse_json(resp, "list_connected_social_accounts") or []
        return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []

    def update_social_account(self, account_id: str, patch: Dict[str, Any]) -> Dict[str, Any]:
        """Patch a social_accounts row by id."""
        body = dict(patch)
        body.setdefault("updated_at", _now_iso())
        resp = self._request(
            "PATCH",
            "/rest/v1/social_accounts",
            params={"id": f"eq.{account_id}"},
            json_body=body,
            headers={"Prefer": "return=representation"},
            expected_statuses=(200,),
        )
        rows = self._parse_json(resp, "update_social_account") or []
        return rows[0] if isinstance(rows, list) and rows else {}

    def list_publications_for_run(self, run_id: str) -> List[Dict[str, Any]]:
        """Return all publications rows for a run."""
        resp = self._request(
            "GET",
            "/rest/v1/publications",
            params={"run_id": f"eq.{run_id}", "select": "*"},
            expected_statuses=(200,),
        )
        rows = self._parse_json(resp, "list_publications_for_run") or []
        return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []

    def list_published_publications(self, user_id: str, platform: str) -> List[Dict[str, Any]]:
        """Return published publications rows for a user and platform."""
        resp = self._request(
            "GET",
            "/rest/v1/publications",
            params={
                "user_id": f"eq.{user_id}",
                "platform": f"eq.{platform}",
                "status": "eq.published",
                "select": "*",
            },
            expected_statuses=(200,),
        )
        rows = self._parse_json(resp, "list_published_publications") or []
        return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []

    def upsert_publication(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Upsert a publication row keyed by (run_id, platform)."""
        body = dict(payload)
        body.setdefault("updated_at", _now_iso())
        resp = self._request(
            "POST",
            "/rest/v1/publications",
            params={"on_conflict": "run_id,platform"},
            json_body=body,
            headers={"Prefer": "resolution=merge-duplicates,return=representation"},
            expected_statuses=(200, 201),
        )
        rows = self._parse_json(resp, "upsert_publication") or []
        return rows[0] if isinstance(rows, list) and rows else {}

    def upsert_post_metrics(self, rows: Sequence[Dict[str, Any]]) -> None:
        """Upsert post_metrics rows keyed by (user_id, platform, external_post_id)."""
        if not rows:
            return
        self._request(
            "POST",
            "/rest/v1/post_metrics",
            params={"on_conflict": "user_id,platform,external_post_id"},
            json_body=list(rows),
            headers={"Prefer": "resolution=merge-duplicates,return=minimal"},
            expected_statuses=(200, 201, 204),
        )

    def upsert_account_metrics(self, rows: Sequence[Dict[str, Any]]) -> None:
        """Upsert account_metrics_daily rows keyed by (user_id, platform, metric_date)."""
        if not rows:
            return
        self._request(
            "POST",
            "/rest/v1/account_metrics_daily",
            params={"on_conflict": "user_id,platform,metric_date"},
            json_body=list(rows),
            headers={"Prefer": "resolution=merge-duplicates,return=minimal"},
            expected_statuses=(200, 201, 204),
        )

