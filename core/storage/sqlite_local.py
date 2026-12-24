"""Local SQLite + filesystem run-folder implementation of StorageBackend."""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

import yaml

from core.contracts import RunSpec
from core.env import PROJECT_ROOT, load_project_env
from core.storage.base import StorageBackend

DEFAULT_STAGES = ["content", "video_gen", "sync_merge", "qc", "posting"]


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _normalize_user_id(user_id: Optional[str]) -> str:
    cleaned = (user_id or "").strip() if isinstance(user_id, str) else ""
    return cleaned or "local"


class LocalSQLiteStorage(StorageBackend):
    """Stores relational metadata in SQLite (core.db) and runs under runs/."""

    def __init__(
        self,
        db_path: Optional[Union[str, Path]] = None,
        base_dir: Optional[Union[str, Path]] = None,
    ) -> None:
        self.db_path = Path(db_path) if db_path is not None else None
        self.base_dir = Path(base_dir) if base_dir is not None else None

    # ------------------------------------------------------------------
    # Path helpers & schema initialization
    # ------------------------------------------------------------------
    def resolve_db_path(self) -> Path:
        if self.db_path is not None:
            return self.db_path
        load_project_env()
        env_path = os.getenv("CORE_DB_PATH")
        if env_path:
            return Path(env_path)
        return PROJECT_ROOT / "data" / "core.db"

    def resolve_runs_dir(self, base_dir: Optional[Union[str, Path]] = None) -> Path:
        if base_dir is not None:
            return Path(base_dir)
        if self.base_dir is not None:
            return self.base_dir
        val = os.getenv("IG_AGENT_RUNS_DIR", "").strip()
        if val:
            return Path(val)
        return PROJECT_ROOT / "runs"

    def init_core_db(self) -> Path:
        """Initialize core SQLite database and llm_calls table (with migrations)."""
        path = self.resolve_db_path()
        path.parent.mkdir(parents=True, exist_ok=True)

        conn = sqlite3.connect(path, timeout=10.0)
        try:
            with conn:
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS llm_calls (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        ts TEXT NOT NULL,
                        run_id TEXT,
                        agent TEXT NOT NULL,
                        provider TEXT NOT NULL,
                        model TEXT NOT NULL,
                        tokens_in INTEGER NOT NULL,
                        tokens_out INTEGER NOT NULL,
                        cost_usd REAL,
                        latency_ms INTEGER NOT NULL,
                        success INTEGER NOT NULL,
                        backup_used INTEGER NOT NULL,
                        error TEXT,
                        user_id TEXT DEFAULT 'local'
                    )
                """)
                cursor = conn.execute("PRAGMA table_info(llm_calls)")
                table_info = cursor.fetchall()
                col_names = [row[1] for row in table_info]
                cost_col = next((row for row in table_info if row[1] == "cost_usd"), None)
                if cost_col is not None and int(cost_col[3]) == 1:
                    # Migrate legacy schema where cost_usd was NOT NULL
                    has_user_id = "user_id" in col_names
                    user_id_expr = "COALESCE(user_id, 'local')" if has_user_id else "'local'"
                    conn.execute("DROP TABLE IF EXISTS llm_calls_new")
                    conn.execute("""
                        CREATE TABLE llm_calls_new (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            ts TEXT NOT NULL,
                            run_id TEXT,
                            agent TEXT NOT NULL,
                            provider TEXT NOT NULL,
                            model TEXT NOT NULL,
                            tokens_in INTEGER NOT NULL,
                            tokens_out INTEGER NOT NULL,
                            cost_usd REAL,
                            latency_ms INTEGER NOT NULL,
                            success INTEGER NOT NULL,
                            backup_used INTEGER NOT NULL,
                            error TEXT,
                            user_id TEXT DEFAULT 'local'
                        )
                    """)
                    conn.execute(f"""
                        INSERT INTO llm_calls_new (
                            id, ts, run_id, agent, provider, model, tokens_in, tokens_out,
                            cost_usd, latency_ms, success, backup_used, error, user_id
                        )
                        SELECT
                            id, ts, run_id, agent, provider, model, tokens_in, tokens_out,
                            cost_usd, latency_ms, success, backup_used, error, {user_id_expr}
                        FROM llm_calls
                    """)
                    conn.execute("DROP TABLE llm_calls")
                    conn.execute("ALTER TABLE llm_calls_new RENAME TO llm_calls")
                elif "user_id" not in col_names:
                    conn.execute("ALTER TABLE llm_calls ADD COLUMN user_id TEXT DEFAULT 'local'")
        finally:
            conn.close()
        return path

    def init_db(self) -> Path:
        """Initialize all tables (llm_calls, agent_settings, api_keys, social_accounts)."""
        path = self.init_core_db()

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
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS social_accounts (
                        user_id TEXT NOT NULL,
                        platform TEXT NOT NULL,
                        account_id TEXT NOT NULL,
                        encrypted_token TEXT NOT NULL,
                        expires_at TEXT,
                        metadata_json TEXT,
                        updated_at TEXT NOT NULL,
                        PRIMARY KEY (user_id, platform)
                    )
                """)
        finally:
            conn.close()
        return path

    # ------------------------------------------------------------------
    # Settings
    # ------------------------------------------------------------------
    def save_agent_settings(
        self,
        agent: str,
        user_id: str,
        config: Dict[str, Any],
    ) -> None:
        path = self.init_db()
        now_utc = _now_iso()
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
        self,
        agent: str,
        user_id: str,
    ) -> Optional[Dict[str, Any]]:
        path = self.init_db()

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
        self,
        agent: str,
        user_id: str,
    ) -> bool:
        path = self.init_db()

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
        self,
        user_id: str,
    ) -> Dict[str, Dict[str, Any]]:
        path = self.init_db()

        conn = sqlite3.connect(path, timeout=10.0)
        try:
            cursor = conn.execute(
                "SELECT agent, config_json FROM agent_settings WHERE user_id = ?",
                (user_id,),
            )
            return {agent: json.loads(config_json) for agent, config_json in cursor.fetchall()}
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # API Keys
    # ------------------------------------------------------------------
    def save_api_key(
        self,
        key_name: str,
        user_id: str,
        ciphertext: str,
        last4: str,
    ) -> None:
        path = self.init_db()
        now_utc = _now_iso()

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
        self,
        key_name: str,
        user_id: str,
    ) -> Optional[Dict[str, Any]]:
        path = self.init_db()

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
        self,
        key_name: str,
        user_id: str,
    ) -> bool:
        path = self.init_db()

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
        self,
        user_id: str,
    ) -> List[Dict[str, Any]]:
        path = self.init_db()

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

    # ------------------------------------------------------------------
    # Social Accounts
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
        path = self.init_db()
        now_utc = _now_iso()
        metadata_json = json.dumps(metadata, sort_keys=True) if metadata is not None else None

        conn = sqlite3.connect(path, timeout=10.0)
        try:
            with conn:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO social_accounts (
                        user_id, platform, account_id, encrypted_token,
                        expires_at, metadata_json, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (user_id, platform, account_id, encrypted_token, expires_at, metadata_json, now_utc),
                )
        finally:
            conn.close()

    def get_social_account_record(
        self,
        platform: str,
        user_id: str,
    ) -> Optional[Dict[str, Any]]:
        path = self.init_db()

        conn = sqlite3.connect(path, timeout=10.0)
        try:
            cursor = conn.execute(
                """
                SELECT platform, account_id, encrypted_token, expires_at, metadata_json, updated_at
                FROM social_accounts
                WHERE user_id = ? AND platform = ?
                """,
                (user_id, platform),
            )
            row = cursor.fetchone()
            if not row:
                return None
            metadata = json.loads(row[4]) if row[4] else {}
            return {
                "platform": row[0],
                "account_id": row[1],
                "encrypted_token": row[2],
                "expires_at": row[3],
                "metadata": metadata,
                "metadata_json": row[4],
                "updated_at": row[5],
            }
        finally:
            conn.close()

    def delete_social_account(
        self,
        platform: str,
        user_id: str,
    ) -> bool:
        path = self.init_db()

        conn = sqlite3.connect(path, timeout=10.0)
        try:
            with conn:
                cursor = conn.execute(
                    "DELETE FROM social_accounts WHERE user_id = ? AND platform = ?",
                    (user_id, platform),
                )
                return cursor.rowcount > 0
        finally:
            conn.close()

    def list_social_accounts(
        self,
        user_id: str,
    ) -> List[Dict[str, Any]]:
        path = self.init_db()

        conn = sqlite3.connect(path, timeout=10.0)
        try:
            cursor = conn.execute(
                """
                SELECT platform, account_id, expires_at, metadata_json, updated_at
                FROM social_accounts
                WHERE user_id = ?
                ORDER BY platform ASC
                """,
                (user_id,),
            )
            results: List[Dict[str, Any]] = []
            for platform, account_id, expires_at, metadata_json, updated_at in cursor.fetchall():
                metadata = json.loads(metadata_json) if metadata_json else {}
                results.append(
                    {
                        "platform": platform,
                        "account_id": account_id,
                        "expires_at": expires_at,
                        "metadata": metadata,
                        "updated_at": updated_at,
                    }
                )
            return results
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Usage Logs (llm_calls)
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
        from core.llm.providers import redact_secrets

        path = self.init_core_db()
        now_utc = _now_iso()
        safe_error = redact_secrets(error) if error is not None else None
        cost_val = None if cost_usd is None else float(cost_usd)

        conn = sqlite3.connect(path, timeout=10.0)
        try:
            with conn:
                conn.execute(
                    """
                    INSERT INTO llm_calls (
                        ts, run_id, agent, provider, model, tokens_in, tokens_out,
                        cost_usd, latency_ms, success, backup_used, error, user_id
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        now_utc,
                        run_id,
                        agent,
                        provider,
                        model,
                        int(tokens_in),
                        int(tokens_out),
                        cost_val,
                        int(latency_ms),
                        1 if success else 0,
                        1 if backup_used else 0,
                        safe_error,
                        _normalize_user_id(user_id),
                    ),
                )
        finally:
            conn.close()

    def list_llm_calls(
        self,
        user_id: str = "local",
        agent: Optional[str] = None,
        limit: int = 10,
        run_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        path = self.resolve_db_path()
        if not path.exists():
            return []

        norm_user = _normalize_user_id(user_id)
        conditions: List[str] = []
        params: List[Any] = []

        if norm_user == "local":
            conditions.append("(user_id = ? OR user_id IS NULL)")
            params.append("local")
        else:
            conditions.append("user_id = ?")
            params.append(norm_user)

        if agent is not None:
            conditions.append("agent = ?")
            params.append(agent)
        if run_id is not None:
            conditions.append("run_id = ?")
            params.append(run_id)

        where_clause = " AND ".join(conditions)
        sql = f"""
            SELECT id, ts, run_id, agent, provider, model, tokens_in, tokens_out,
                   cost_usd, latency_ms, success, backup_used, error, user_id
            FROM llm_calls
            WHERE {where_clause}
            ORDER BY id DESC
            LIMIT ?
        """
        params.append(int(limit))

        conn = sqlite3.connect(path, timeout=10.0)
        try:
            cursor = conn.execute(sql, params)
            rows = cursor.fetchall()
            return [
                {
                    "id": row[0],
                    "ts": row[1],
                    "run_id": row[2],
                    "agent": row[3],
                    "provider": row[4],
                    "model": row[5],
                    "tokens_in": row[6],
                    "tokens_out": row[7],
                    "cost_usd": row[8],
                    "latency_ms": row[9],
                    "success": bool(row[10]),
                    "backup_used": bool(row[11]),
                    "error": row[12],
                    "user_id": _normalize_user_id(row[13]),
                }
                for row in rows
            ]
        except sqlite3.OperationalError:
            return []
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Run Status (local run folders)
    # ------------------------------------------------------------------
    def _get_run_dir(self, run_id: str, base_dir: Optional[Union[str, Path]] = None) -> Path:
        return self.resolve_runs_dir(base_dir) / run_id

    def create_run(
        self,
        spec: RunSpec,
        base_dir: Optional[Union[str, Path]] = None,
    ) -> str:
        ts_str = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        short_uid = uuid.uuid4().hex[:6]
        run_id = f"run_{ts_str}_{short_uid}"

        owner = _normalize_user_id(getattr(spec, "user_id", None))
        spec_dict = spec.to_dict()
        spec_dict["user_id"] = owner

        run_dir = self._get_run_dir(run_id, base_dir=base_dir)
        run_dir.mkdir(parents=True, exist_ok=True)

        spec_path = run_dir / "spec.yaml"
        with open(spec_path, "w", encoding="utf-8") as f:
            yaml.safe_dump(spec_dict, f, sort_keys=False)

        now = _now_iso()
        run_meta = {
            "run_id": run_id,
            "user_id": owner,
            "status": "CREATED",
            "created_at": now,
            "updated_at": now,
            "worker_pid": None,
            "worker_started_at": None,
            "heartbeat_at": None,
            "spec": spec_dict,
            "stages": {stage: {"status": "pending"} for stage in DEFAULT_STAGES},
        }
        self.save_run(run_dir, run_meta)

        events_path = run_dir / "events.jsonl"
        events_path.touch()
        self.append_event(run_dir, "run_created", {"user_id": owner, "spec": spec_dict})

        return run_id

    def append_event(
        self,
        run_dir: Union[str, Path],
        event_type: str,
        data: Optional[Dict[str, Any]] = None,
    ) -> None:
        events_path = Path(run_dir) / "events.jsonl"
        record = {
            "ts": _now_iso(),
            "event": event_type,
            "data": data or {},
        }
        with open(events_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")

    def load_run(
        self,
        run_id_or_dir: Union[str, Path],
        base_dir: Optional[Union[str, Path]] = None,
    ) -> Dict[str, Any]:
        path = Path(run_id_or_dir)
        if not path.is_dir():
            path = self._get_run_dir(str(run_id_or_dir), base_dir=base_dir)
        run_json_path = path / "run.json"
        if not run_json_path.exists():
            raise FileNotFoundError(f"Run metadata not found at {run_json_path}")
        with open(run_json_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError(f"Run metadata at {run_json_path} must be a JSON object")
        data["user_id"] = _normalize_user_id(data.get("user_id"))
        return data

    def save_run(
        self,
        run_dir: Union[str, Path],
        run_data: Dict[str, Any],
    ) -> None:
        target_dir = Path(run_dir)
        target_dir.mkdir(parents=True, exist_ok=True)
        run_data["updated_at"] = _now_iso()
        run_json_path = target_dir / "run.json"

        fd, tmp_name = tempfile.mkstemp(dir=target_dir, prefix="run_", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(run_data, f, indent=2)
                f.flush()
                try:
                    os.fsync(f.fileno())
                except OSError:
                    pass
            os.replace(tmp_name, run_json_path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def record_worker_start(
        self,
        run_dir: Union[str, Path],
        pid: Optional[int] = None,
    ) -> None:
        data = self.load_run(run_dir)
        now = _now_iso()
        data["worker_pid"] = os.getpid() if pid is None else pid
        data["worker_started_at"] = now
        data["heartbeat_at"] = now
        self.save_run(run_dir, data)

    def record_worker_heartbeat(
        self,
        run_dir: Union[str, Path],
    ) -> None:
        data = self.load_run(run_dir)
        data["heartbeat_at"] = _now_iso()
        self.save_run(run_dir, data)

    def clear_worker(
        self,
        run_dir: Union[str, Path],
    ) -> None:
        data = self.load_run(run_dir)
        data["worker_pid"] = None
        data["heartbeat_at"] = _now_iso()
        self.save_run(run_dir, data)

    def list_runs(
        self,
        base_dir: Optional[Union[str, Path]] = None,
        user_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        from core.runfolder import detect_interrupted

        root = self.resolve_runs_dir(base_dir)
        if not root.exists():
            return []
        runs: List[Dict[str, Any]] = []
        for entry in root.iterdir():
            if not entry.is_dir():
                continue
            run_json = entry / "run.json"
            if not run_json.exists():
                continue
            try:
                data = self.load_run(entry)
                if user_id is not None and _normalize_user_id(data.get("user_id")) != user_id:
                    continue
                runs.append(detect_interrupted(data))
            except Exception:
                continue
        runs.sort(key=lambda r: r.get("created_at", ""), reverse=True)
        return runs

    def update_stage_status(
        self,
        run_dir: Union[str, Path],
        stage: str,
        status: str,
        summary: str = "",
        error: Optional[str] = None,
        outputs: Optional[Dict[str, str]] = None,
    ) -> None:
        data = self.load_run(run_dir)
        stages = data.setdefault("stages", {})
        stage_entry = stages.setdefault(stage, {})
        stage_entry["status"] = status
        if summary:
            stage_entry["summary"] = summary
        if error is not None:
            if error:
                stage_entry["error"] = error
            else:
                stage_entry.pop("error", None)
        if outputs:
            stage_entry["outputs"] = outputs
        stage_entry["updated_at"] = _now_iso()
        data["heartbeat_at"] = _now_iso()
        self.save_run(run_dir, data)

        self.append_event(
            run_dir,
            f"stage_{stage}_{status}",
            {"stage": stage, "status": status, "summary": summary, "error": error},
        )
