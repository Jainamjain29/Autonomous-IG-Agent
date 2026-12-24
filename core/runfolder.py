"""Run folder creation, atomic status tracking, worker heartbeat, and event journaling."""
from __future__ import annotations

import ctypes
import json
import os
import sys
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

import yaml

from core.contracts import RunSpec
from core.env import PROJECT_ROOT

DEFAULT_STAGES = ["content", "video_gen", "sync_merge", "qc", "posting"]


class RunLockError(RuntimeError):
    """Raised when an exclusive per-run lock cannot be acquired."""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def get_default_runs_dir() -> Path:
    """Return the default runs directory from IG_AGENT_RUNS_DIR or <PROJECT_ROOT>/runs."""
    val = os.getenv("IG_AGENT_RUNS_DIR", "").strip()
    if val:
        return Path(val)
    return PROJECT_ROOT / "runs"


def _resolve_base_dir(base_dir: Optional[Union[str, Path]]) -> Path:
    return get_default_runs_dir() if base_dir is None else Path(base_dir)


def get_run_dir(run_id: str, base_dir: Optional[Union[str, Path]] = None) -> Path:
    """Return the Path to a run directory given its ID."""
    return _resolve_base_dir(base_dir) / run_id


def is_pid_alive(pid: Optional[int]) -> bool:
    """Return True if a process with the given PID appears to be running."""
    if pid is None or not isinstance(pid, int) or pid <= 0:
        return False

    if sys.platform == "win32":
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        try:
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not handle:
                return False
            try:
                exit_code = ctypes.c_ulong()
                if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return exit_code.value == STILL_ACTIVE
                return False
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return False

    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def detect_interrupted(run_data: Dict[str, Any]) -> Dict[str, Any]:
    """Return run_data copy marked INTERRUPTED if RUNNING with a dead worker PID.

    Non-RUNNING states including WAITING_FOR_QUOTA and PUBLISHING are preserved.
    """
    status = run_data.get("status")
    if status == "WAITING_FOR_QUOTA" or status != "RUNNING":
        return run_data
    worker_pid = run_data.get("worker_pid")
    if worker_pid is not None and not is_pid_alive(worker_pid):
        result = dict(run_data)
        result["status"] = "INTERRUPTED"
        result["interrupted_reason"] = f"Worker process (PID {worker_pid}) is no longer running."
        return result
    return run_data


def assert_run_owner(run_data: Dict[str, Any], user_id: Optional[str]) -> str:
    """Verify run_data is owned by user_id when user_id is specified.

    Missing or empty user_id on legacy runs is treated as 'local'.
    Raises PermissionError on mismatch. Returns normalized owner user_id.
    """
    owner = (run_data.get("user_id") or "").strip() or "local"
    if user_id is not None and owner != user_id:
        run_id = run_data.get("run_id", "<unknown>")
        raise PermissionError(
            f"Access denied: run '{run_id}' does not belong to user '{user_id}'."
        )
    return owner


class RunLock:
    """Exclusive per-run advisory/atomic file lock stored at <run_dir>/.run.lock."""

    def __init__(self, run_dir: Union[str, Path], operation: str) -> None:
        self.run_dir = Path(run_dir)
        self.operation = operation
        self.lock_path = self.run_dir / ".run.lock"
        self._token = uuid.uuid4().hex
        self._acquired = False

    def acquire(self) -> "RunLock":
        """Acquire the run lock atomically, taking over stale dead-owner locks."""
        stale_retries = 0
        corrupt_waited = False
        while True:
            try:
                fd = os.open(
                    str(self.lock_path),
                    os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                    0o644,
                )
            except FileExistsError:
                try:
                    raw = self.lock_path.read_text(encoding="utf-8")
                except FileNotFoundError:
                    if stale_retries < 1:
                        stale_retries += 1
                        continue
                    raise RunLockError(
                        f"Run '{self.run_dir.name}' is already locked."
                    )
                except OSError as exc:
                    raise RunLockError(
                        f"Run '{self.run_dir.name}' lock file is unreadable: {exc}"
                    ) from exc

                try:
                    data = json.loads(raw)
                    if not isinstance(data, dict):
                        raise ValueError("Lock payload is not a JSON object")
                except (json.JSONDecodeError, ValueError):
                    try:
                        age = time.time() - self.lock_path.stat().st_mtime
                    except FileNotFoundError:
                        if stale_retries < 1:
                            stale_retries += 1
                            continue
                        raise RunLockError(
                            f"Run '{self.run_dir.name}' is already locked."
                        )
                    except OSError:
                        age = 0.0

                    if age > 2.0 and stale_retries < 1:
                        try:
                            self.lock_path.unlink()
                        except FileNotFoundError:
                            pass
                        stale_retries += 1
                        continue
                    if not corrupt_waited:
                        corrupt_waited = True
                        time.sleep(0.05)
                        continue
                    raise RunLockError(
                        f"Run '{self.run_dir.name}' lock file is corrupted or incomplete."
                    )

                pid = data.get("pid")
                owner_op = data.get("operation", "unknown")
                if (
                    isinstance(pid, int)
                    and not isinstance(pid, bool)
                    and pid > 0
                    and is_pid_alive(pid)
                ):
                    raise RunLockError(
                        f"Run '{self.run_dir.name}' is already locked by PID {pid} ({owner_op})."
                    )

                # Owner PID is dead, missing, or invalid -> remove stale lock and retry once.
                if stale_retries < 1:
                    try:
                        self.lock_path.unlink()
                    except FileNotFoundError:
                        pass
                    stale_retries += 1
                    continue
                raise RunLockError(
                    f"Run '{self.run_dir.name}' is already locked by PID {pid} ({owner_op})."
                )

            try:
                payload = {
                    "pid": os.getpid(),
                    "operation": self.operation,
                    "started_at": _now_iso(),
                    "token": self._token,
                }
                encoded = json.dumps(payload).encode("utf-8")
                view = memoryview(encoded)
                while view:
                    written = os.write(fd, view)
                    view = view[written:]
            except Exception:
                os.close(fd)
                try:
                    self.lock_path.unlink()
                except OSError:
                    pass
                raise
            else:
                os.close(fd)

            self._acquired = True
            return self

    def release(self) -> None:
        """Release the lock only if this instance still owns it."""
        if not self._acquired:
            return
        self._acquired = False
        try:
            data = json.loads(self.lock_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, OSError, json.JSONDecodeError, ValueError):
            return
        if (
            isinstance(data, dict)
            and data.get("pid") == os.getpid()
            and data.get("token") == self._token
        ):
            try:
                self.lock_path.unlink()
            except FileNotFoundError:
                pass

    def __enter__(self) -> "RunLock":
        return self.acquire()

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.release()


def create_run(spec: RunSpec, base_dir: Optional[Union[str, Path]] = None) -> str:
    """Create a new run directory with spec.yaml, run.json, and events.jsonl.

    Returns the created run_id. Initial status is CREATED until execute_run() starts.
    """
    from core.storage import get_storage

    return get_storage(base_dir=base_dir).create_run(spec, base_dir=base_dir)


def append_event(
    run_dir: Union[str, Path], event_type: str, data: Optional[Dict[str, Any]] = None
) -> None:
    """Append a structured event line to events.jsonl."""
    from core.storage import get_storage

    get_storage().append_event(run_dir, event_type, data=data)


def load_run(
    run_id_or_dir: Union[str, Path],
    base_dir: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    """Load and return run.json, defaulting missing user_id to 'local'."""
    from core.storage import get_storage

    return get_storage(base_dir=base_dir).load_run(run_id_or_dir, base_dir=base_dir)


def save_run(run_dir: Union[str, Path], run_data: Dict[str, Any]) -> None:
    """Atomically persist run_data to run.json (temp file + os.replace)."""
    from core.storage import get_storage

    get_storage().save_run(run_dir, run_data)


def record_worker_start(run_dir: Union[str, Path], pid: Optional[int] = None) -> None:
    """Record active worker PID and initial heartbeat in run.json."""
    from core.storage import get_storage

    get_storage().record_worker_start(run_dir, pid=pid)


def record_worker_heartbeat(run_dir: Union[str, Path]) -> None:
    """Update heartbeat timestamp in run.json."""
    from core.storage import get_storage

    get_storage().record_worker_heartbeat(run_dir)


def clear_worker(run_dir: Union[str, Path]) -> None:
    """Clear worker PID metadata once execution exits cleanly."""
    from core.storage import get_storage

    get_storage().clear_worker(run_dir)


def list_runs(
    base_dir: Optional[Union[str, Path]] = None,
    user_id: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """List runs under base_dir sorted newest-first, with INTERRUPTED detection."""
    from core.storage import get_storage

    return get_storage(base_dir=base_dir).list_runs(base_dir=base_dir, user_id=user_id)


def update_stage_status(
    run_dir: Union[str, Path],
    stage: str,
    status: str,
    summary: str = "",
    error: Optional[str] = None,
    outputs: Optional[Dict[str, str]] = None,
) -> None:
    """Update status of a specific stage inside run.json and record an event."""
    from core.storage import get_storage

    get_storage().update_stage_status(
        run_dir,
        stage,
        status,
        summary=summary,
        error=error,
        outputs=outputs,
    )
