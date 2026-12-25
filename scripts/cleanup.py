"""Daily Supabase Storage retention cleanup script.

Removes expired work archives (7-day retention) and expired reels/thumbnails
(30-day retention), and reports total storage usage against the 1 GB free-tier
cap.

CRITICAL PUBLIC REPO LOGGING RULE:
Stdout/stderr logs may show ONLY aggregate counts and MB totals. NEVER log
user IDs, run IDs, object paths, filenames, secrets, or signed URLs.
"""
from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, TextIO

os.environ["IG_AGENT_DISABLE_DOTENV"] = "1"

WORK_BUCKET = "work"
REELS_BUCKET = "reels"
UPLOADS_BUCKET = "uploads"
ALL_BUCKETS = (UPLOADS_BUCKET, REELS_BUCKET, WORK_BUCKET)

FREE_TIER_CAP_BYTES = 1_073_741_824  # 1 GB (1024 MiB)
BYTES_PER_MB = 1_048_576.0
WARN_USAGE_RATIO = 0.80

_PATH_OWNER_ERROR = "Object path does not belong to the run owner."


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def validate_owner_path(
    path: str,
    owner_id: str,
    bucket: Optional[str] = None,
) -> str:
    """Validate that a storage object path strictly belongs to `owner_id`.

    If `bucket` is supplied and `path` starts with that exact single
    `<bucket>/` prefix, it is stripped before validating `<owner_id>/...`.
    Returns the validated relative object path starting with `<owner_id>/`.
    Raises `PermissionError` on any violation.
    """
    if not isinstance(owner_id, str) or not owner_id:
        raise PermissionError(_PATH_OWNER_ERROR)
    if owner_id != owner_id.strip():
        raise PermissionError(_PATH_OWNER_ERROR)
    if owner_id == "local" or "/" in owner_id or "\\" in owner_id or ".." in owner_id:
        raise PermissionError(_PATH_OWNER_ERROR)
    if _has_control_chars(owner_id):
        raise PermissionError(_PATH_OWNER_ERROR)

    if not isinstance(path, str) or not path:
        raise PermissionError(_PATH_OWNER_ERROR)
    if path != path.strip() or not path.strip():
        raise PermissionError(_PATH_OWNER_ERROR)
    if _has_control_chars(path):
        raise PermissionError(_PATH_OWNER_ERROR)
    if path.startswith("/") or "\\" in path or "//" in path or ".." in path:
        raise PermissionError(_PATH_OWNER_ERROR)

    cleaned = path
    if bucket is not None:
        if not isinstance(bucket, str) or not bucket or bucket != bucket.strip():
            raise PermissionError(_PATH_OWNER_ERROR)
        if "/" in bucket or "\\" in bucket or ".." in bucket or _has_control_chars(bucket):
            raise PermissionError(_PATH_OWNER_ERROR)
        bucket_prefix = f"{bucket}/"
        if cleaned.startswith(bucket_prefix):
            cleaned = cleaned[len(bucket_prefix) :]

    owner_prefix = f"{owner_id}/"
    if not cleaned.startswith(owner_prefix):
        raise PermissionError(_PATH_OWNER_ERROR)

    remainder = cleaned[len(owner_prefix) :]
    if not remainder:
        raise PermissionError(_PATH_OWNER_ERROR)
    segments = remainder.split("/")
    if any(seg in ("", ".", "..") for seg in segments):
        raise PermissionError(_PATH_OWNER_ERROR)

    return cleaned


def _strip_bucket_prefix(bucket: str, path: str) -> str:
    cleaned = str(path or "").strip().lstrip("/")
    prefix = f"{bucket}/"
    if cleaned.startswith(prefix):
        return cleaned[len(prefix) :]
    return cleaned


def _parse_iso(ts: Any) -> Optional[datetime]:
    if not ts:
        return None
    raw = str(ts).strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _is_expired(row: Dict[str, Any], field: str, cutoff: datetime) -> bool:
    expires_at = _parse_iso(row.get(field))
    if expires_at is None:
        return False
    return expires_at <= cutoff


def _create_default_storage() -> Any:
    from core.storage.supabase_rest import SupabaseRESTStorage

    url = os.environ["SUPABASE_URL"].strip()
    key = os.environ["SUPABASE_SECRET_KEY"].strip()
    return SupabaseRESTStorage(supabase_url=url, secret_key=key)


def _check_required_env() -> list[str]:
    required = ("SUPABASE_URL", "SUPABASE_SECRET_KEY")
    return [name for name in required if not (os.getenv(name) or "").strip()]


def run_cleanup(
    *,
    storage: Any = None,
    dry_run: bool = False,
    now: Optional[datetime] = None,
    log_stream: Optional[TextIO] = None,
) -> Dict[str, Any]:
    """Delete expired work archives and videos, and return usage metrics."""
    out = log_stream if log_stream is not None else sys.stdout

    if storage is None:
        missing = _check_required_env()
        if missing:
            out.write(f"cleanup status=config_missing missing={','.join(missing)}\n")
            out.flush()
            return {"ok": False, "error": "config_missing"}
        storage = _create_default_storage()

    cutoff = (
        now.astimezone(timezone.utc)
        if now is not None and now.tzinfo is not None
        else (now.replace(tzinfo=timezone.utc) if now is not None else datetime.now(timezone.utc))
    )
    cutoff_iso = cutoff.isoformat()

    work_deleted = 0
    videos_deleted = 0
    thumbs_deleted = 0
    errors = 0

    # 1. Expired work archives (7-day retention)
    expired_work_runs = storage.list_expired_runs("work_expires_at", cutoff_iso) or []
    for run in expired_work_runs:
        if not isinstance(run, dict):
            continue
        if not _is_expired(run, "work_expires_at", cutoff):
            continue
        raw_work_path = run.get("work_path")
        work_path = "" if raw_work_path is None else str(raw_work_path)
        run_id = str(run.get("id") or run.get("run_id") or "").strip()
        owner_id = str(run.get("user_id") or "").strip()
        if not work_path.strip() or not run_id:
            continue
        try:
            safe_work_path = validate_owner_path(work_path, owner_id, bucket=WORK_BUCKET)
            if not dry_run:
                storage.delete_object(WORK_BUCKET, safe_work_path)
                storage.patch_run(run_id, {"work_path": ""})
            work_deleted += 1
        except Exception:
            errors += 1

    # 2. Expired videos and thumbnails (30-day retention)
    expired_video_runs = storage.list_expired_runs("video_expires_at", cutoff_iso) or []
    for run in expired_video_runs:
        if not isinstance(run, dict):
            continue
        if not _is_expired(run, "video_expires_at", cutoff):
            continue
        if str(run.get("status") or "").strip().upper() in ("PUBLISHING", "PUBLISH_UNCERTAIN"):
            continue
        raw_video_path = run.get("video_path")
        raw_thumb_path = run.get("thumbnail_path")
        video_path = "" if raw_video_path is None else str(raw_video_path)
        thumb_path = "" if raw_thumb_path is None else str(raw_thumb_path)
        has_video = bool(video_path.strip())
        has_thumb = bool(thumb_path.strip())
        run_id = str(run.get("id") or run.get("run_id") or "").strip()
        owner_id = str(run.get("user_id") or "").strip()
        if not run_id or (not has_video and not has_thumb):
            continue
        pending_deletes: List[tuple[str, str]] = []
        if has_video:
            try:
                safe_video_path = validate_owner_path(
                    video_path, owner_id, bucket=REELS_BUCKET
                )
                pending_deletes.append(("video", safe_video_path))
            except Exception:
                errors += 1
        if has_thumb:
            try:
                safe_thumb_path = validate_owner_path(
                    thumb_path, owner_id, bucket=REELS_BUCKET
                )
                pending_deletes.append(("thumb", safe_thumb_path))
            except Exception:
                errors += 1
        if not pending_deletes:
            continue
        patch: Dict[str, Any] = {}
        for kind, safe_path in pending_deletes:
            try:
                if not dry_run:
                    storage.delete_object(REELS_BUCKET, safe_path)
                if kind == "video":
                    patch["video_path"] = ""
                    videos_deleted += 1
                else:
                    patch["thumbnail_path"] = ""
                    thumbs_deleted += 1
            except Exception:
                errors += 1
        if patch and not dry_run:
            try:
                storage.patch_run(run_id, patch)
            except Exception:
                errors += 1

    # 3. Bucket usage report vs 1 GB free-tier cap (counts and MB only!)
    bucket_bytes: Dict[str, int] = {}
    for bucket in ALL_BUCKETS:
        try:
            usage = int(storage.get_bucket_usage_bytes(bucket) or 0)
        except Exception:
            usage = 0
            errors += 1
        bucket_bytes[bucket] = max(0, usage)

    total_bytes = sum(bucket_bytes.values())
    usage_pct = (total_bytes / FREE_TIER_CAP_BYTES) * 100.0 if FREE_TIER_CAP_BYTES > 0 else 0.0
    status_label = "ok" if errors == 0 else "partial"

    out.write(
        f"cleanup status={status_label} dry_run={str(bool(dry_run)).lower()} "
        f"work_deleted={work_deleted} videos_deleted={videos_deleted} "
        f"thumbs_deleted={thumbs_deleted} errors={errors}\n"
    )
    for bucket in ALL_BUCKETS:
        mb = bucket_bytes[bucket] / BYTES_PER_MB
        out.write(f"storage_usage bucket={bucket} mb={mb:.2f}\n")
    out.write(
        f"storage_usage bucket=total mb={total_bytes / BYTES_PER_MB:.2f} "
        f"cap_mb={FREE_TIER_CAP_BYTES / BYTES_PER_MB:.2f} pct={usage_pct:.1f}\n"
    )
    if total_bytes >= int(FREE_TIER_CAP_BYTES * WARN_USAGE_RATIO):
        out.write(f"storage_alert level=warning pct={usage_pct:.1f}\n")
    out.flush()

    return {
        "ok": errors == 0,
        "dry_run": bool(dry_run),
        "work_deleted": work_deleted,
        "videos_deleted": videos_deleted,
        "thumbs_deleted": thumbs_deleted,
        "errors": errors,
        "bucket_bytes": bucket_bytes,
        "total_bytes": total_bytes,
        "cap_bytes": FREE_TIER_CAP_BYTES,
        "usage_pct": round(usage_pct, 2),
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="StreamOvate Studio storage cleanup")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Report what would be deleted without removing objects or updating rows.",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)
    result = run_cleanup(dry_run=args.dry_run)
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
