"""Headless reel worker invoked by GitHub Actions (workflow_dispatch).

CRITICAL PUBLIC REPO LOGGING RULE:
This repository and its GitHub Actions logs are public. Stdout/stderr output
from this module may contain ONLY `job=<id> stage=<stage> status=<status>` (or
static config-missing variable names). Topics, scripts, captions, emails, API
keys, signed URLs, AI replies, and raw error bodies must NEVER be printed.
"""
from __future__ import annotations

import argparse
import contextlib
import dataclasses
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, TextIO, Tuple

import yaml

# Disable .env loading immediately so the worker never reads a server .env file.
os.environ["IG_AGENT_DISABLE_DOTENV"] = "1"

from core.contracts import CharacterImage, CharacterModel, RunSpec  # noqa: E402
from core.llm.providers import redact_secrets  # noqa: E402
from core.storage import get_storage, set_default_storage  # noqa: E402

STAGE_LABELS: Dict[str, str] = {
    "content": "Content & Script",
    "video_gen": "Generating Video",
    "sync_merge": "Voice & Subtitles",
    "qc": "Quality Check",
}

WORK_BUCKET = "work"
REELS_BUCKET = "reels"
UPLOADS_BUCKET = "uploads"

WORK_RETENTION_DAYS = 7
VIDEO_RETENTION_DAYS = 30
HEARTBEAT_INTERVAL_SECONDS = 60.0

_EXCLUDED_ARCHIVE_DIR_NAMES = frozenset(
    {"frames", "raw_frames", "tmp", "__pycache__", "inputs"}
)
_EXCLUDED_ARCHIVE_FILE_NAMES = frozenset({".run.lock"})
_ARCHIVE_TOP_FILES = frozenset({"run.json", "spec.yaml", "events.jsonl"})
_ARCHIVE_TOP_DIRS = frozenset({"content", "video_gen", "sync_merge", "qc"})

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE)
_JWT_RE = re.compile(r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")
_SUPABASE_KEY_RE = re.compile(r"(?:sb_secret_|sb_publishable_|sbp_)[A-Za-z0-9._-]{8,}")
_SIGNED_URL_RE = re.compile(
    r"https?://[^\s'\"<>]*(?:/object/sign/|[?&](?:token|sig|signature|x-amz-|api_key|apikey|access_token)=)[^\s'\"<>]*",
    re.IGNORECASE,
)
_URL_SECRET_PARAM_RE = re.compile(
    r"([?&](?:token|sig|signature|api_key|apikey|access_token|secret)=)[^&\s'\"<>]+",
    re.IGNORECASE,
)
_SAFE_ID_RE = re.compile(r"[^A-Za-z0-9_-]+")
_MODE_MAP: Dict[str, str] = {
    "topic": "generate",
    "generate": "generate",
    "script": "script",
    "character": "character",
    "video": "video",
}


class _JobCancelledError(RuntimeError):
    """Raised internally when a job is cancelled by the user."""


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _now_iso(now: Optional[datetime] = None) -> str:
    dt = now if now is not None else _now_utc()
    return dt.astimezone(timezone.utc).isoformat()


def _safe_id(value: str) -> str:
    cleaned = _SAFE_ID_RE.sub("", str(value or "").strip())
    return cleaned[:128] or "unknown"


def _log_status(
    job_id: str,
    stage: str,
    status: str,
    stream: Optional[TextIO] = None,
) -> None:
    """Emit a strictly sanitized status line suitable for public CI logs."""
    target = stream if stream is not None else sys.stdout
    line = f"job={_safe_id(job_id)} stage={_safe_id(stage)} status={_safe_id(status)}\n"
    target.write(line)
    target.flush()


def sanitize_error(
    message: Any,
    extra_secrets: Sequence[str] = (),
    max_length: int = 500,
) -> str:
    """Redact API keys, emails, bearer tokens, JWTs, and signed URLs from error text."""
    env_secrets = [
        os.getenv("SUPABASE_SECRET_KEY", ""),
        os.getenv("SETTINGS_MASTER_KEY", ""),
        os.getenv("SUPABASE_SERVICE_ROLE_KEY", ""),
    ]
    all_secrets = [s for s in (*extra_secrets, *env_secrets) if s]
    text = redact_secrets("" if message is None else str(message), extra_secrets=all_secrets)
    text = _SIGNED_URL_RE.sub("[REDACTED_URL]", text)
    text = _URL_SECRET_PARAM_RE.sub(r"\1***REDACTED***", text)
    text = _BEARER_RE.sub(r"\1***REDACTED***", text)
    text = _JWT_RE.sub("***REDACTED***", text)
    text = _SUPABASE_KEY_RE.sub("***REDACTED***", text)
    text = _EMAIL_RE.sub("[REDACTED_EMAIL]", text)
    text = " ".join(text.split())
    if len(text) > max_length:
        text = text[: max_length - 3] + "..."
    return text


def _strip_bucket_prefix(bucket: str, path: str) -> str:
    cleaned = str(path or "").strip().lstrip("/")
    prefix = f"{bucket}/"
    if cleaned.startswith(prefix):
        return cleaned[len(prefix) :]
    return cleaned


def _is_not_found_error(exc: Exception) -> bool:
    if isinstance(exc, FileNotFoundError):
        return True
    status_code = getattr(exc, "status_code", None)
    if status_code == 404:
        return True
    resp = getattr(exc, "response", None)
    if resp is not None and getattr(resp, "status_code", None) == 404:
        return True
    msg = str(exc).lower()
    return "404" in msg or "not found" in msg or "no such file" in msg


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _safe_extract_tar(archive_path: Path, dest_dir: Path) -> None:
    """Safely extract a .tar.gz archive preventing path traversal and link escapes."""
    dest_root = dest_dir.resolve()
    dest_dir.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive_path, "r:gz") as tf:
        for member in tf.getmembers():
            name = member.name.replace("\\", "/")
            if not name or name.startswith("/") or ".." in Path(name).parts:
                continue
            if member.issym() or member.islnk() or member.isdev():
                continue
            target = (dest_root / name).resolve()
            try:
                target.relative_to(dest_root)
            except ValueError:
                continue
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            elif member.isfile():
                target.parent.mkdir(parents=True, exist_ok=True)
                extracted = tf.extractfile(member)
                if extracted is None:
                    continue
                with extracted, open(target, "wb") as out_fh:
                    shutil.copyfileobj(extracted, out_fh)


def _build_work_archive(run_dir: Path, archive_path: Path) -> bool:
    """Create a compressed work archive keeping resumable pipeline artifacts."""
    if not run_dir.exists():
        return False

    archive_path.parent.mkdir(parents=True, exist_ok=True)
    added = 0
    with tarfile.open(archive_path, "w:gz") as tf:
        for top_name in sorted(_ARCHIVE_TOP_FILES):
            candidate = run_dir / top_name
            if candidate.is_file():
                tf.add(candidate, arcname=top_name, recursive=False)
                added += 1

        for dir_name in sorted(_ARCHIVE_TOP_DIRS):
            top_dir = run_dir / dir_name
            if not top_dir.is_dir():
                continue
            for root, dirs, files in os.walk(top_dir):
                dirs[:] = sorted(
                    d for d in dirs if d not in _EXCLUDED_ARCHIVE_DIR_NAMES
                )
                for fname in sorted(files):
                    if fname in _EXCLUDED_ARCHIVE_FILE_NAMES:
                        continue
                    fpath = Path(root) / fname
                    if not fpath.is_file():
                        continue
                    arcname = fpath.relative_to(run_dir).as_posix()
                    tf.add(fpath, arcname=arcname, recursive=False)
                    added += 1

    if added == 0:
        archive_path.unlink(missing_ok=True)
        return False
    return True


def _has_resumable_progress(run_dir: Path) -> bool:
    """Return True if any stage produced output or completed so Resume is useful."""
    run_json = run_dir / "run.json"
    if run_json.is_file():
        try:
            data = json.loads(run_json.read_text(encoding="utf-8"))
            for stage_info in (data.get("stages") or {}).values():
                if isinstance(stage_info, dict) and stage_info.get("status") in (
                    "ok",
                    "waiting_for_quota",
                ):
                    return True
        except Exception:
            pass

    for subdir in ("content", "video_gen", "sync_merge", "qc"):
        path = run_dir / subdir
        if path.is_dir() and any(path.rglob("*")):
            return True
    return False


def _find_ffmpeg_exe() -> Optional[str]:
    try:
        import imageio_ffmpeg  # type: ignore

        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe and Path(exe).exists():
            return exe
    except Exception:
        pass
    return shutil.which("ffmpeg")


def _extract_thumbnail(video_path: Path, thumb_path: Path) -> Optional[Path]:
    """Best-effort JPEG frame extraction from final MP4 using ffmpeg."""
    ffmpeg_exe = _find_ffmpeg_exe()
    if not ffmpeg_exe or not video_path.is_file():
        return None
    thumb_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        ffmpeg_exe,
        "-y",
        "-i",
        str(video_path),
        "-ss",
        "00:00:00.500",
        "-frames:v",
        "1",
        "-q:v",
        "2",
        str(thumb_path),
    ]
    try:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=60,
            check=False,
        )
        if proc.returncode == 0 and thumb_path.is_file() and thumb_path.stat().st_size > 0:
            return thumb_path
    except Exception:
        pass
    thumb_path.unlink(missing_ok=True)
    return None


def _format_stages_payload(raw_stages: Any) -> Dict[str, Dict[str, Any]]:
    """Attach plain-language labels to stage statuses and redact any error text."""
    result: Dict[str, Dict[str, Any]] = {}
    stages_map = raw_stages if isinstance(raw_stages, dict) else {}
    for stage_key, label in STAGE_LABELS.items():
        entry = stages_map.get(stage_key)
        if isinstance(entry, dict):
            item: Dict[str, Any] = {
                "label": label,
                "status": str(entry.get("status") or "pending"),
            }
            if entry.get("summary"):
                item["summary"] = sanitize_error(entry.get("summary"), max_length=240)
            if entry.get("error"):
                item["error"] = sanitize_error(entry.get("error"), max_length=300)
            if entry.get("updated_at"):
                item["updated_at"] = entry.get("updated_at")
            result[stage_key] = item
        else:
            result[stage_key] = {"label": label, "status": "pending"}
    return result


def _load_json_safe(path: Path) -> Optional[Dict[str, Any]]:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _resolve_final_video_path(run_dir: Path, spec: RunSpec) -> Optional[Path]:
    if spec.mode.lower() == "video" and spec.video_path:
        candidate = Path(spec.video_path)
        if candidate.is_file():
            return candidate
        rel = run_dir / candidate
        if rel.is_file():
            return rel

    sync_out = _load_json_safe(run_dir / "sync_merge" / "output.json")
    if sync_out:
        raw_vp = sync_out.get("video_path")
        if raw_vp:
            candidate = Path(str(raw_vp))
            if candidate.is_file():
                return candidate
            for base in (run_dir, run_dir.parent):
                rel = base / candidate
                if rel.is_file():
                    return rel
    return None


def _download_optional_object(
    storage: Any,
    bucket: str,
    path: str,
    dest: Path,
) -> bool:
    clean_path = _strip_bucket_prefix(bucket, path)
    if not clean_path:
        return False
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        result = storage.download_object(bucket, clean_path, str(dest))
    except Exception as exc:
        if _is_not_found_error(exc):
            dest.unlink(missing_ok=True)
            return False
        raise
    if result is False:
        dest.unlink(missing_ok=True)
        return False
    return dest.is_file()


def _build_run_spec(
    run_row: Dict[str, Any],
    owner_id: str,
    run_id: str,
    run_dir: Path,
    storage: Any,
) -> RunSpec:
    raw_mode = str(run_row.get("mode") or "generate").strip().lower()
    mode = _MODE_MAP.get(raw_mode, "generate")

    platforms = run_row.get("platforms") or ["instagram"]
    if isinstance(platforms, str):
        platforms = [p.strip() for p in platforms.split(",") if p.strip()] or ["instagram"]

    extra: Dict[str, Any] = {}
    if run_row.get("voice"):
        extra["voice"] = str(run_row["voice"])
    if isinstance(run_row.get("extra"), dict):
        extra.update(run_row["extra"])

    video_path: Optional[str] = None
    input_video_path = str(run_row.get("input_video_path") or "").strip()
    if mode == "video" and input_video_path:
        suffix = Path(input_video_path).suffix or ".mp4"
        local_video = run_dir / "inputs" / f"input_video{suffix}"
        if _download_optional_object(storage, UPLOADS_BUCKET, input_video_path, local_video):
            video_path = str(local_video)

    # Prefer frozen character_snapshot on the run row; fall back to get_run_characters().
    snapshot = run_row.get("character_snapshot")
    raw_chars: List[Dict[str, Any]] = []
    if isinstance(snapshot, list) and snapshot:
        raw_chars = [c for c in snapshot if isinstance(c, dict)]
    elif hasattr(storage, "get_run_characters"):
        fetched = storage.get_run_characters(run_id)
        if isinstance(fetched, list):
            raw_chars = [c for c in fetched if isinstance(c, dict)]

    character_models: List[CharacterModel] = []
    first_local_image: Optional[str] = None
    first_char_desc: Optional[str] = None

    for idx, ch in enumerate(raw_chars):
        cid = str(ch.get("id") or f"char_{idx + 1}").strip() or f"char_{idx + 1}"
        cname = str(ch.get("name") or f"Character {idx + 1}").strip() or f"Character {idx + 1}"
        cdesc = str(
            ch.get("description") or ch.get("character_text") or ch.get("prompt") or ""
        ).strip()
        if first_char_desc is None and cdesc:
            first_char_desc = cdesc

        local_images: List[CharacterImage] = []
        raw_imgs = ch.get("images")
        if isinstance(raw_imgs, list) and raw_imgs:
            for img_idx, img in enumerate(raw_imgs):
                if not isinstance(img, dict):
                    continue
                remote_path = str(
                    img.get("path") or img.get("image_path") or img.get("storage_path") or ""
                ).strip()
                if not remote_path:
                    continue
                suffix = Path(remote_path).suffix or ".png"
                local_img = run_dir / "inputs" / "characters" / f"char_{idx}_img_{img_idx}{suffix}"
                if _download_optional_object(storage, UPLOADS_BUCKET, remote_path, local_img):
                    local_path_str = str(local_img)
                    if first_local_image is None:
                        first_local_image = local_path_str
                    local_images.append(
                        CharacterImage(
                            label=str(img.get("label") or f"Image {img_idx + 1}").strip(),
                            path=local_path_str,
                            mime_type=str(img.get("mime_type") or "image/png").strip() or "image/png",
                            sort_order=int(img.get("sort_order", img_idx) or 0),
                        )
                    )
        else:
            img_remote = str(
                ch.get("image_path") or ch.get("storage_path") or ch.get("path") or ""
            ).strip()
            if img_remote:
                suffix = Path(img_remote).suffix or ".png"
                local_img = run_dir / "inputs" / "characters" / f"char_{idx}{suffix}"
                if _download_optional_object(storage, UPLOADS_BUCKET, img_remote, local_img):
                    local_path_str = str(local_img)
                    if first_local_image is None:
                        first_local_image = local_path_str
                    local_images.append(
                        CharacterImage(
                            label=str(ch.get("label") or "Front").strip() or "Front",
                            path=local_path_str,
                            mime_type=str(ch.get("mime_type") or "image/png").strip() or "image/png",
                            sort_order=0,
                        )
                    )

        local_images.sort(key=lambda item: item.sort_order)
        character_models.append(
            CharacterModel(
                id=cid,
                name=cname,
                description=cdesc,
                images=local_images,
            )
        )

    character_text = str(run_row.get("character_description") or "").strip() or first_char_desc
    character_image: Optional[str] = first_local_image

    spec_kwargs: Dict[str, Any] = {
        "mode": mode,
        "topic": run_row.get("topic") or None,
        "script": run_row.get("script") or None,
        "character_text": character_text,
        "character_image": character_image,
        "video_path": video_path,
        "platforms": list(platforms),
        "video_engine": run_row.get("video_engine") or None,
        "user_id": owner_id,
        "extra": extra,
    }
    if character_models:
        if any(f.name == "characters" for f in dataclasses.fields(RunSpec)):
            spec_kwargs["characters"] = character_models
        else:
            extra["characters"] = [m.to_dict() for m in character_models]

    return RunSpec(**spec_kwargs)


def _write_initial_run_files(run_dir: Path, run_id: str, owner_id: str, spec: RunSpec) -> Dict[str, Any]:
    """Initialize local run.json and spec.yaml matching LocalSQLiteStorage layout."""
    run_dir.mkdir(parents=True, exist_ok=True)
    spec_dict = spec.to_dict()
    spec_dict["user_id"] = owner_id
    (run_dir / "spec.yaml").write_text(yaml.safe_dump(spec_dict, sort_keys=False), encoding="utf-8")

    now_iso = _now_iso()
    run_data: Dict[str, Any] = {
        "run_id": run_id,
        "user_id": owner_id,
        "status": "CREATED",
        "created_at": now_iso,
        "updated_at": now_iso,
        "spec": spec_dict,
        "stages": {
            stage: {"status": "pending", "summary": "", "error": ""}
            for stage in ("content", "video_gen", "sync_merge", "qc", "posting")
        },
    }
    (run_dir / "run.json").write_text(json.dumps(run_data, indent=2), encoding="utf-8")
    events_path = run_dir / "events.jsonl"
    if not events_path.exists():
        events_path.write_text("", encoding="utf-8")
    return run_data


class _WorkerStorageProxy:
    """Proxies StorageBackend calls: local run.json to temp dir, DB/API calls to Supabase."""

    def __init__(
        self,
        inner: Any,
        *,
        job_id: str,
        run_id: str,
        cancel_event: threading.Event,
        log_stream: TextIO,
        local_run_storage: Any = None,
    ) -> None:
        self._inner = inner
        self._local = local_run_storage
        self._job_id = job_id
        self._run_id = run_id
        self._cancel_event = cancel_event
        self._log_stream = log_stream
        self._lock = threading.Lock()
        self.stages: Dict[str, Dict[str, Any]] = {}
        self.current_stage = "pipeline"

    def _check_cancelled(self) -> None:
        if self._cancel_event.is_set():
            raise _JobCancelledError("Job was cancelled by user.")
        try:
            job = self._inner.get_job(self._job_id)
            if isinstance(job, dict) and job.get("status") == "cancelled":
                self._cancel_event.set()
                raise _JobCancelledError("Job was cancelled by user.")
        except _JobCancelledError:
            raise
        except Exception:
            pass

    def create_run(self, spec: Any, base_dir: Any = None) -> str:
        target = self._local if self._local is not None else self._inner
        return target.create_run(spec, base_dir=base_dir)

    def load_run(self, run_id_or_dir: Any, base_dir: Any = None) -> Dict[str, Any]:
        target = self._local if self._local is not None else self._inner
        return target.load_run(run_id_or_dir, base_dir=base_dir)

    def save_run(self, run_dir: Any, run_data: Dict[str, Any]) -> None:
        target = self._local if self._local is not None else self._inner
        target.save_run(run_dir, run_data)

    def list_runs(self, base_dir: Any = None, user_id: Optional[str] = None) -> List[Dict[str, Any]]:
        target = self._local if self._local is not None else self._inner
        return target.list_runs(base_dir=base_dir, user_id=user_id)

    def record_worker_start(self, run_dir: Any, pid: Optional[int] = None) -> None:
        target = self._local if self._local is not None else self._inner
        target.record_worker_start(run_dir, pid=pid)

    def record_worker_heartbeat(self, run_dir: Any) -> None:
        target = self._local if self._local is not None else self._inner
        target.record_worker_heartbeat(run_dir)

    def clear_worker(self, run_dir: Any) -> None:
        target = self._local if self._local is not None else self._inner
        target.clear_worker(run_dir)

    def append_event(self, run_dir: Any, event_type: str, data: Optional[Dict[str, Any]] = None) -> None:
        target = self._local if self._local is not None else self._inner
        target.append_event(run_dir, event_type, data=data)

    def update_stage_status(
        self,
        run_dir: Any,
        stage: str,
        status: str,
        summary: str = "",
        error: Optional[str] = None,
        outputs: Optional[Dict[str, str]] = None,
    ) -> None:
        if status == "running":
            self._check_cancelled()

        with self._lock:
            self.current_stage = stage
            self.stages[stage] = {
                "status": status,
                "summary": summary or "",
                "error": sanitize_error(error) if error else "",
                "updated_at": _now_iso(),
            }
            stages_snapshot = _format_stages_payload(self.stages)

        target = self._local if self._local is not None else self._inner
        if hasattr(target, "update_stage_status"):
            target.update_stage_status(
                run_dir,
                stage,
                status,
                summary=summary,
                error=error,
                outputs=outputs,
            )

        try:
            self._inner.patch_run(self._run_id, {"stages": stages_snapshot})
        except Exception:
            pass

        _log_status(self._job_id, stage, status, stream=self._log_stream)

        if status in ("ok", "skipped"):
            self._check_cancelled()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def _start_heartbeat(
    storage: Any,
    job_id: str,
    interval_s: float,
    cancel_event: threading.Event,
) -> Tuple[threading.Event, threading.Thread]:
    stop_event = threading.Event()

    def _loop() -> None:
        while not stop_event.wait(timeout=interval_s):
            try:
                storage.update_job(job_id, {"heartbeat_at": _now_iso()})
            except Exception:
                pass
            try:
                job = storage.get_job(job_id)
                if isinstance(job, dict) and job.get("status") == "cancelled":
                    cancel_event.set()
                    return
            except Exception:
                pass

    thread = threading.Thread(target=_loop, name=f"worker-hb-{_safe_id(job_id)}", daemon=True)
    thread.start()
    return stop_event, thread


def _upload_work_archive(
    storage: Any,
    owner_id: str,
    run_id: str,
    run_dir: Path,
    workdir: Path,
) -> Optional[str]:
    archive_file = workdir / "work.tar.gz"
    if not _build_work_archive(run_dir, archive_file):
        return None
    remote_path = f"{owner_id}/{run_id}/work.tar.gz"
    storage.upload_object(
        WORK_BUCKET,
        remote_path,
        str(archive_file),
        content_type="application/gzip",
        upsert=True,
    )
    return remote_path


def _extract_content_fields(run_dir: Path) -> Dict[str, Any]:
    plan = _load_json_safe(run_dir / "content" / "plan.json")
    if not plan:
        return {}
    hashtags = plan.get("hashtags")
    if not isinstance(hashtags, list):
        hashtags = []
    raw_script = plan.get("script")
    if isinstance(raw_script, str) and raw_script.strip():
        script_result = raw_script
    else:
        script_result = json.dumps(plan)
    return {
        "title": str(plan.get("title") or ""),
        "caption": str(plan.get("caption") or ""),
        "hashtags": [str(h) for h in hashtags],
        "script_result": script_result,
    }


def _create_default_storage() -> Any:
    from core.storage.supabase_rest import SupabaseRESTStorage

    url = os.environ["SUPABASE_URL"].strip()
    key = os.environ["SUPABASE_SECRET_KEY"].strip()
    return SupabaseRESTStorage(supabase_url=url, secret_key=key)


def _check_required_env() -> List[str]:
    required = ("SUPABASE_URL", "SUPABASE_SECRET_KEY", "SETTINGS_MASTER_KEY")
    return [name for name in required if not (os.getenv(name) or "").strip()]


def run_worker(
    job_id: str,
    *,
    storage: Any = None,
    pipeline_module: Any = None,
    temp_root: Optional[Path] = None,
    heartbeat_interval_s: float = HEARTBEAT_INTERVAL_SECONDS,
    log_stream: Optional[TextIO] = None,
) -> int:
    """Execute a single queued reel job end-to-end.

    Returns 0 on success, already-claimed/cancelled, or waiting_for_quota;
    returns 1 on failure or configuration error.
    """
    os.environ["IG_AGENT_DISABLE_DOTENV"] = "1"
    out_stream = log_stream if log_stream is not None else sys.stdout

    if not job_id or not str(job_id).strip():
        out_stream.write("worker status=missing_job_id\n")
        out_stream.flush()
        return 1

    if storage is None:
        missing = _check_required_env()
        if missing:
            out_stream.write(f"worker status=config_missing missing={','.join(missing)}\n")
            out_stream.flush()
            return 1
        try:
            storage = _create_default_storage()
        except Exception:
            _log_status(job_id, "init", "failed", stream=out_stream)
            return 1

    # Atomically claim the job.
    try:
        claimed_job = storage.claim_job(job_id)
    except Exception:
        _log_status(job_id, "claim", "failed", stream=out_stream)
        return 1

    if claimed_job is None:
        _log_status(job_id, "claim", "skipped", stream=out_stream)
        return 0

    run_id = str(claimed_job.get("run_id") or "").strip()
    if not run_id:
        try:
            storage.update_job(
                job_id,
                {
                    "status": "failed",
                    "error": "Job is missing run_id.",
                    "finished_at": _now_iso(),
                },
            )
        except Exception:
            pass
        _log_status(job_id, "init", "failed", stream=out_stream)
        return 1

    prev_storage = None
    try:
        prev_storage = get_storage()
    except Exception:
        prev_storage = None

    safe_job = _safe_id(job_id)
    base_tmp = Path(temp_root) if temp_root is not None else Path(tempfile.gettempdir())
    workdir = base_tmp / f"ig_worker_{safe_job}"
    if workdir.exists():
        shutil.rmtree(workdir, ignore_errors=True)
    workdir.mkdir(parents=True, exist_ok=True)

    runs_base = workdir / "runs"
    run_dir = runs_base / run_id
    run_dir.mkdir(parents=True, exist_ok=True)

    cancel_event = threading.Event()
    stop_hb_event, hb_thread = _start_heartbeat(
        storage, job_id, heartbeat_interval_s, cancel_event
    )

    from core.storage.sqlite_local import LocalSQLiteStorage

    local_run_storage = LocalSQLiteStorage(
        db_path=workdir / "worker_local.db",
        base_dir=runs_base,
    )
    proxy = _WorkerStorageProxy(
        storage,
        job_id=job_id,
        run_id=run_id,
        cancel_event=cancel_event,
        log_stream=out_stream,
        local_run_storage=local_run_storage,
    )

    owner_id = ""
    current_stage = "setup"

    try:
        set_default_storage(proxy)

        run_row = storage.get_run_by_id(run_id)
        if not isinstance(run_row, dict):
            raise RuntimeError("Run record was not found.")

        owner_id = str(run_row.get("user_id") or "").strip()
        if not owner_id or owner_id == "local":
            raise PermissionError("Run owner is missing or invalid for cloud execution.")

        # Download prior work archive if present so interrupted/quota runs resume cleanly.
        work_remote = str(
            run_row.get("work_path") or f"{owner_id}/{run_id}/work.tar.gz"
        ).strip()
        archive_dest = workdir / "downloaded_work.tar.gz"
        if _download_optional_object(storage, WORK_BUCKET, work_remote, archive_dest):
            _safe_extract_tar(archive_dest, run_dir)
            archive_dest.unlink(missing_ok=True)

        is_resume = (run_dir / "run.json").is_file()
        spec = _build_run_spec(run_row, owner_id, run_id, run_dir, storage)

        if not is_resume:
            _write_initial_run_files(run_dir, run_id, owner_id, spec)
        else:
            # Refresh spec inside run.json so newly downloaded local input paths are valid.
            existing_meta = _load_json_safe(run_dir / "run.json") or {}
            existing_stages = existing_meta.get("stages")
            if isinstance(existing_stages, dict):
                proxy.stages.update(existing_stages)
            spec_dict = spec.to_dict()
            spec_dict["user_id"] = owner_id
            existing_meta["user_id"] = owner_id
            existing_meta["spec"] = spec_dict
            (run_dir / "run.json").write_text(
                json.dumps(existing_meta, indent=2), encoding="utf-8"
            )

        if cancel_event.is_set():
            raise _JobCancelledError("Job was cancelled by user.")

        if pipeline_module is None:
            import core.pipeline as pipeline_module  # type: ignore

        current_stage = "pipeline"
        # Suppress any stdout/stderr emitted by agents or third-party libs so
        # topics, scripts, captions, emails, API keys, or URLs never hit public logs.
        with (
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            if is_resume:
                pipeline_module.resume_run(run_id, base_dir=runs_base, user_id=owner_id)
            else:
                pipeline_module.execute_run(run_id, base_dir=runs_base, user_id=owner_id)

        run_meta = _load_json_safe(run_dir / "run.json") or {}
        final_status = str(run_meta.get("status") or "FAILED").upper()
        stages_payload = _format_stages_payload(run_meta.get("stages") or proxy.stages)
        now = _now_utc()
        now_iso = _now_iso(now)

        if final_status == "WAITING_FOR_QUOTA":
            current_stage = "upload"
            work_path = _upload_work_archive(storage, owner_id, run_id, run_dir, workdir)
            plain_err = sanitize_error(
                run_meta.get("error")
                or "Daily AI quota reached. Resume after the quota resets."
            )
            run_patch: Dict[str, Any] = {
                "status": "WAITING_FOR_QUOTA",
                "quota_reset_at": run_meta.get("quota_reset_at"),
                "error_message": plain_err,
                "stages": stages_payload,
                "finished_at": now_iso,
            }
            if work_path:
                run_patch["work_path"] = work_path
                run_patch["work_expires_at"] = _now_iso(
                    now + timedelta(days=WORK_RETENTION_DAYS)
                )
            storage.patch_run(run_id, run_patch)
            storage.update_job(
                job_id,
                {
                    "status": "waiting_for_quota",
                    "error": plain_err,
                    "finished_at": now_iso,
                    "heartbeat_at": now_iso,
                },
            )
            _log_status(job_id, "worker", "waiting_for_quota", stream=out_stream)
            return 0

        if final_status == "PENDING_APPROVAL":
            current_stage = "upload"
            video_file = _resolve_final_video_path(run_dir, spec)
            video_sha256: Optional[str] = None
            video_remote: Optional[str] = None
            thumb_remote: Optional[str] = None

            if video_file and video_file.is_file():
                video_sha256 = _sha256_file(video_file)
                video_remote = f"{owner_id}/{run_id}/reel.mp4"
                storage.upload_object(
                    REELS_BUCKET,
                    video_remote,
                    str(video_file),
                    content_type="video/mp4",
                    upsert=True,
                )
                thumb_file = _extract_thumbnail(video_file, workdir / "thumb.jpg")
                if thumb_file and thumb_file.is_file():
                    thumb_remote = f"{owner_id}/{run_id}/thumb.jpg"
                    storage.upload_object(
                        REELS_BUCKET,
                        thumb_remote,
                        str(thumb_file),
                        content_type="image/jpeg",
                        upsert=True,
                    )

            work_path = _upload_work_archive(storage, owner_id, run_id, run_dir, workdir)
            qc_report = _load_json_safe(run_dir / "qc" / "report.json") or {}
            if video_sha256:
                qc_report = dict(qc_report)
                qc_report["video_sha256"] = video_sha256

            content_fields = _extract_content_fields(run_dir)
            run_patch = {
                "status": "PENDING_APPROVAL",
                "video_path": video_remote or "",
                "thumbnail_path": thumb_remote or "",
                "work_path": work_path or "",
                "qc_report": qc_report,
                "stages": stages_payload,
                "error_message": "",
                "quota_reset_at": None,
                "finished_at": now_iso,
                "work_expires_at": _now_iso(now + timedelta(days=WORK_RETENTION_DAYS)),
                "video_expires_at": _now_iso(now + timedelta(days=VIDEO_RETENTION_DAYS)),
                **content_fields,
            }
            storage.patch_run(run_id, run_patch)
            storage.update_job(
                job_id,
                {
                    "status": "succeeded",
                    "error": "",
                    "finished_at": now_iso,
                    "heartbeat_at": now_iso,
                },
            )
            _log_status(job_id, "worker", "ok", stream=out_stream)
            return 0

        # Pipeline returned FAILED or unexpected status.
        current_stage = proxy.current_stage or "pipeline"
        plain_err = sanitize_error(
            run_meta.get("error") or "Video generation did not complete successfully."
        )
        work_path = None
        if _has_resumable_progress(run_dir):
            work_path = _upload_work_archive(storage, owner_id, run_id, run_dir, workdir)
        run_patch = {
            "status": "FAILED",
            "error_message": plain_err,
            "stages": stages_payload,
            "finished_at": now_iso,
        }
        if work_path:
            run_patch["work_path"] = work_path
            run_patch["work_expires_at"] = _now_iso(
                now + timedelta(days=WORK_RETENTION_DAYS)
            )
        storage.patch_run(run_id, run_patch)
        storage.update_job(
            job_id,
            {
                "status": "failed",
                "error": plain_err,
                "finished_at": now_iso,
                "heartbeat_at": now_iso,
            },
        )
        _log_status(job_id, current_stage, "failed", stream=out_stream)
        return 1

    except _JobCancelledError:
        now = _now_utc()
        now_iso = _now_iso(now)
        work_path = None
        if owner_id and owner_id != "local" and _has_resumable_progress(run_dir):
            try:
                work_path = _upload_work_archive(storage, owner_id, run_id, run_dir, workdir)
            except Exception:
                pass
        run_patch = {
            "status": "CANCELLED",
            "stages": _format_stages_payload(proxy.stages),
            "finished_at": now_iso,
        }
        if work_path:
            run_patch["work_path"] = work_path
            run_patch["work_expires_at"] = _now_iso(
                now + timedelta(days=WORK_RETENTION_DAYS)
            )
        try:
            storage.patch_run(run_id, run_patch)
        except Exception:
            pass
        try:
            storage.update_job(
                job_id,
                {
                    "status": "cancelled",
                    "finished_at": now_iso,
                    "heartbeat_at": now_iso,
                },
            )
        except Exception:
            pass
        _log_status(job_id, "worker", "cancelled", stream=out_stream)
        return 0

    except Exception as exc:
        now = _now_utc()
        now_iso = _now_iso(now)
        plain_err = sanitize_error(exc) or "Worker encountered an unexpected error."
        work_path = None
        if owner_id and owner_id != "local" and _has_resumable_progress(run_dir):
            try:
                work_path = _upload_work_archive(storage, owner_id, run_id, run_dir, workdir)
            except Exception:
                pass
        run_patch = {
            "status": "FAILED",
            "error_message": plain_err,
            "stages": _format_stages_payload(proxy.stages),
            "finished_at": now_iso,
        }
        if work_path:
            run_patch["work_path"] = work_path
            run_patch["work_expires_at"] = _now_iso(
                now + timedelta(days=WORK_RETENTION_DAYS)
            )
        try:
            storage.patch_run(run_id, run_patch)
        except Exception:
            pass
        try:
            storage.update_job(
                job_id,
                {
                    "status": "failed",
                    "error": plain_err,
                    "finished_at": now_iso,
                    "heartbeat_at": now_iso,
                },
            )
        except Exception:
            pass
        _log_status(job_id, current_stage, "failed", stream=out_stream)
        return 1

    finally:
        stop_hb_event.set()
        hb_thread.join(timeout=2.0)
        set_default_storage(prev_storage)
        shutil.rmtree(workdir, ignore_errors=True)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="StreamOvate Studio headless worker")
    parser.add_argument("--job-id", default=os.getenv("JOB_ID", "").strip())
    args = parser.parse_args(list(argv) if argv is not None else None)
    return run_worker(args.job_id)


if __name__ == "__main__":
    sys.exit(main())
