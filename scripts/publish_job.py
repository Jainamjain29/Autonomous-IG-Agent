"""Worker handler for `publish` jobs (Instagram Login + YouTube Shorts).

Never uses server .env credentials, never edits ig_service.py, never logs
tokens, captions, or signed URLs. Enforces approval_hash + video_sha256
verification and never double-posts `published` or `unknown` publications.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence

import requests

from core.settings.crypto import decrypt as fernet_decrypt
from scripts.cleanup import validate_owner_path
from scripts.youtube_upload import (
    DEFAULT_PRIVACY,
    YouTubeUploadError,
    refresh_google_access_token,
    upload_youtube_short,
)

IG_GRAPH_HOST = "graph.instagram.com"
IG_GRAPH_VERSION = "v26.0"
SIGNED_URL_TTL_S = 900
_IG_OVERRIDE_LOCK = threading.Lock()


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _canonicalize(value: Any) -> Any:
    if isinstance(value, list):
        return [_canonicalize(v) for v in value]
    if isinstance(value, dict):
        return {k: _canonicalize(value[k]) for k in sorted(value.keys())}
    return value


def compute_approval_hash(
    *,
    video_path: str,
    video_sha256: str,
    title: str,
    caption: str,
    hashtags: Sequence[str],
    script_result: Any,
) -> str:
    """Match web/netlify/functions/approve-run.ts computeApprovalHash byte-for-byte."""
    payload = {
        "video_path": video_path or "",
        "video_sha256": video_sha256 or "",
        "title": title or "",
        "caption": caption or "",
        "hashtags": list(hashtags) if isinstance(hashtags, (list, tuple)) else [],
        "script_result": script_result if script_result is not None else {},
    }
    canonical = json.dumps(
        _canonicalize(payload), separators=(",", ":"), ensure_ascii=False
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _build_ig_caption(caption: str, hashtags: Sequence[str]) -> str:
    body = (caption or "").strip()
    tags = [str(t).strip() for t in (hashtags or []) if str(t).strip()]
    if not tags:
        return body
    existing_lower = body.lower()
    missing = [
        (t if t.startswith("#") else f"#{t}")
        for t in tags
        if (t if t.startswith("#") else f"#{t}").lower() not in existing_lower
    ]
    if not missing:
        return body
    return f"{body}\n\n{' '.join(missing)}".strip() if body else " ".join(missing)


@contextlib.contextmanager
def _scoped_ig_settings(access_token: str, ig_user_id: str) -> Iterator[None]:
    """Override ig_service.db.get_setting strictly in-process for one user."""
    import ig_service

    overrides = {
        "GRAPH_HOST": IG_GRAPH_HOST,
        "GRAPH_VERSION": IG_GRAPH_VERSION,
        "META_ACCESS_TOKEN": access_token,
        "IG_USER_ID": ig_user_id,
    }
    with _IG_OVERRIDE_LOCK:
        orig_get = ig_service.db.get_setting
        ig_service.db.get_setting = lambda key, default=None: overrides.get(key, default)
        try:
            yield
        finally:
            ig_service.db.get_setting = orig_get


def _fetch_ig_permalink(media_id: str, access_token: str) -> str:
    try:
        resp = requests.get(
            f"https://{IG_GRAPH_HOST}/{IG_GRAPH_VERSION}/{media_id}",
            params={"fields": "permalink", "access_token": access_token},
            timeout=15,
        )
        if resp.status_code == 200:
            data = resp.json() if resp.content else {}
            return str(data.get("permalink") or "").strip()
    except Exception:
        pass
    return ""


def _redact(text: str, *secrets: str) -> str:
    out = str(text or "")
    for sec in secrets:
        if sec:
            out = out.replace(sec, "***")
    return out


def execute_publish_job(
    *,
    job_id: str,
    claimed_job: Dict[str, Any],
    run: Dict[str, Any],
    storage: Any,
    safe_patch_run: Callable[..., Any],
    safe_update_job: Callable[..., Any],
    log_status: Callable[..., None],
    out_stream: Any,
    ig_publisher: Optional[Callable[[str, str], str]] = None,
    yt_uploader: Optional[Callable[..., Any]] = None,
    master_key: Optional[str] = None,
    google_client_id: Optional[str] = None,
    google_client_secret: Optional[str] = None,
) -> int:
    """Execute a `publish` job for one run and return exit code 0 or 1."""
    run_id = str(run.get("id") or claimed_job.get("run_id") or "").strip()
    owner_id = str(run.get("user_id") or "").strip()
    if not owner_id or owner_id == "local" or claimed_job.get("user_id") != owner_id:
        log_status(job_id, "publish", "failed", stream=out_stream)
        return 1

    payload = claimed_job.get("payload") if isinstance(claimed_job.get("payload"), dict) else {}
    raw_platforms = payload.get("platforms") or run.get("platforms") or ["instagram"]
    platforms: List[str] = []
    for p in raw_platforms:
        name = str(p).strip().lower()
        if name in ("instagram", "youtube") and name not in platforms:
            platforms.append(name)
    if not platforms:
        safe_patch_run(
            storage,
            run_id,
            {"status": "APPROVED", "error_message": "No valid platform selected."},
            exclude_statuses=("CANCELLED",),
        )
        safe_update_job(
            storage,
            job_id,
            {"status": "failed", "error": "No valid platform selected.", "finished_at": _now_iso()},
            exclude_statuses=("cancelled",),
        )
        log_status(job_id, "publish", "failed", stream=out_stream)
        return 1

    video_path = str(run.get("video_path") or "").strip()
    if not video_path or not validate_owner_path(video_path, owner_id):
        safe_patch_run(
            storage,
            run_id,
            {"status": "PENDING_APPROVAL", "error_message": "Video file missing or invalid. Please review and approve again."},
            exclude_statuses=("CANCELLED",),
        )
        safe_update_job(
            storage,
            job_id,
            {"status": "failed", "error": "Video path invalid.", "finished_at": _now_iso()},
            exclude_statuses=("cancelled",),
        )
        log_status(job_id, "publish", "failed", stream=out_stream)
        return 1

    # Download video and verify SHA-256 + approval_hash before publishing anything.
    qc_report = run.get("qc_report") if isinstance(run.get("qc_report"), dict) else {}
    expected_sha = str(qc_report.get("video_sha256") or "").strip()
    expected_hash = str(run.get("approval_hash") or "").strip()
    title = str(run.get("title") or "").strip()
    caption = str(run.get("caption") or "").strip()
    hashtags = run.get("hashtags") if isinstance(run.get("hashtags"), list) else []
    script_result = run.get("script_result")

    with tempfile.TemporaryDirectory(prefix="pub_") as tmpdir:
        local_mp4 = Path(tmpdir) / "reel.mp4"
        try:
            storage.download_object("reels", video_path, local_mp4)
        except Exception:
            safe_patch_run(
                storage,
                run_id,
                {"status": "APPROVED", "error_message": "Could not download the approved video."},
                exclude_statuses=("CANCELLED",),
            )
            safe_update_job(
                storage,
                job_id,
                {"status": "failed", "error": "Video download failed.", "finished_at": _now_iso()},
                exclude_statuses=("cancelled",),
            )
            log_status(job_id, "publish", "failed", stream=out_stream)
            return 1

        actual_sha = hashlib.sha256(local_mp4.read_bytes()).hexdigest()
        actual_hash = compute_approval_hash(
            video_path=video_path,
            video_sha256=actual_sha,
            title=title,
            caption=caption,
            hashtags=hashtags,
            script_result=script_result,
        )
        if not expected_hash or (expected_sha and actual_sha != expected_sha) or actual_hash != expected_hash:
            msg = "This Reel or its text changed after approval. Please approve it again before publishing."
            safe_patch_run(
                storage,
                run_id,
                {"status": "PENDING_APPROVAL", "approval_hash": "", "approved_at": None, "error_message": msg},
                exclude_statuses=("CANCELLED",),
            )
            safe_update_job(
                storage,
                job_id,
                {"status": "failed", "error": msg, "finished_at": _now_iso()},
                exclude_statuses=("cancelled",),
            )
            log_status(job_id, "verify_approval", "failed", stream=out_stream)
            return 1

        # Load existing publications so we never double-post published or unknown entries.
        existing_rows = storage.list_publications_for_run(run_id)
        existing_by_platform = {str(r.get("platform") or "").lower(): r for r in existing_rows}

        key_val = master_key if master_key is not None else os.getenv("SETTINGS_MASTER_KEY", "")
        g_id = google_client_id if google_client_id is not None else os.getenv("GOOGLE_CLIENT_ID", "")
        g_secret = (
            google_client_secret
            if google_client_secret is not None
            else os.getenv("GOOGLE_CLIENT_SECRET", "")
        )
        chosen_privacy = str(payload.get("youtube_privacy") or "").strip().lower()

        safe_patch_run(
            storage,
            run_id,
            {"status": "PUBLISHING", "error_message": ""},
            exclude_statuses=("CANCELLED",),
        )

        statuses: Dict[str, str] = {}
        first_error = ""
        for platform in platforms:
            existing = existing_by_platform.get(platform)
            cur_status = str((existing or {}).get("status") or "").lower()
            if cur_status == "published":
                statuses[platform] = "published"
                continue
            if cur_status == "unknown":
                statuses[platform] = "unknown"
                if not first_error:
                    first_error = f"Check your {platform.title()} account before retrying."
                continue

            acct = storage.get_social_account_row(owner_id, platform)
            if not acct or str(acct.get("status") or "") != "connected":
                err = f"Connect {platform.title()} in Accounts before publishing."
                storage.upsert_publication(
                    {
                        "run_id": run_id,
                        "user_id": owner_id,
                        "platform": platform,
                        "status": "failed",
                        "error_message": err,
                        "attempt_count": int((existing or {}).get("attempt_count") or 0),
                    }
                )
                statuses[platform] = "failed"
                first_error = first_error or err
                continue

            attempt_n = int((existing or {}).get("attempt_count") or 0) + 1
            storage.upsert_publication(
                {
                    "run_id": run_id,
                    "user_id": owner_id,
                    "platform": platform,
                    "status": "publishing",
                    "error_message": "",
                    "attempt_count": attempt_n,
                }
            )

            if platform == "instagram":
                access_token = ""
                try:
                    access_token = fernet_decrypt(
                        str(acct.get("access_token_ciphertext") or ""), master_key=key_val
                    )
                    ig_user_id = str(acct.get("external_id") or "").strip()
                    if not access_token or not ig_user_id:
                        raise RuntimeError("Instagram account credentials are incomplete. Reconnect Instagram.")
                    signed_url = storage.create_signed_url("reels", video_path, expires_in=SIGNED_URL_TTL_S)
                    ig_caption = _build_ig_caption(caption, hashtags)
                    if ig_publisher is not None:
                        media_id = str(ig_publisher(signed_url, ig_caption) or "").strip()
                        permalink = ""
                    else:
                        import ig_service

                        with _scoped_ig_settings(access_token, ig_user_id):
                            media_id = str(
                                ig_service.publish_reel(signed_url, ig_caption, publish=True) or ""
                            ).strip()
                        permalink = _fetch_ig_permalink(media_id, access_token) if media_id else ""
                    if not media_id:
                        storage.upsert_publication(
                            {
                                "run_id": run_id,
                                "user_id": owner_id,
                                "platform": "instagram",
                                "status": "unknown",
                                "error_message": "Instagram returned no post ID. Check your account before retrying.",
                                "attempt_count": attempt_n,
                            }
                        )
                        statuses["instagram"] = "unknown"
                        first_error = first_error or "Check Instagram before retrying."
                    else:
                        storage.upsert_publication(
                            {
                                "run_id": run_id,
                                "user_id": owner_id,
                                "platform": "instagram",
                                "status": "published",
                                "external_post_id": media_id,
                                "permalink": permalink,
                                "error_message": "",
                                "attempt_count": attempt_n,
                                "published_at": _now_iso(),
                            }
                        )
                        statuses["instagram"] = "published"
                except Exception as exc:
                    step = getattr(exc, "step", None)
                    transient = bool(getattr(exc, "transient", False))
                    err_text = _redact(str(exc), access_token)[:300]
                    if step == "publish" and transient:
                        storage.upsert_publication(
                            {
                                "run_id": run_id,
                                "user_id": owner_id,
                                "platform": "instagram",
                                "status": "unknown",
                                "error_message": "Instagram publish timed out or dropped. Check your account before retrying.",
                                "attempt_count": attempt_n,
                            }
                        )
                        statuses["instagram"] = "unknown"
                        first_error = first_error or "Check Instagram before retrying."
                    else:
                        storage.upsert_publication(
                            {
                                "run_id": run_id,
                                "user_id": owner_id,
                                "platform": "instagram",
                                "status": "failed",
                                "error_message": err_text or "Instagram publish failed.",
                                "attempt_count": attempt_n,
                            }
                        )
                        statuses["instagram"] = "failed"
                        first_error = first_error or err_text or "Instagram publish failed."

            elif platform == "youtube":
                refresh_tok = ""
                access_tok = ""
                privacy = chosen_privacy or str(acct.get("privacy_default") or DEFAULT_PRIVACY)
                try:
                    refresh_tok = fernet_decrypt(
                        str(acct.get("refresh_token_ciphertext") or ""), master_key=key_val
                    )
                    if not refresh_tok:
                        raise YouTubeUploadError("Reconnect YouTube to publish.")
                    if yt_uploader is not None:
                        vid_id, permalink = yt_uploader(
                            local_mp4, title=title, description=caption, tags=hashtags, privacy=privacy
                        )
                    else:
                        access_tok = refresh_google_access_token(refresh_tok, g_id, g_secret)
                        vid_id, permalink = upload_youtube_short(
                            local_mp4,
                            access_token=access_tok,
                            title=title,
                            description=caption,
                            tags=hashtags,
                            privacy=privacy,
                        )
                    storage.upsert_publication(
                        {
                            "run_id": run_id,
                            "user_id": owner_id,
                            "platform": "youtube",
                            "status": "published",
                            "external_post_id": str(vid_id),
                            "permalink": str(permalink),
                            "privacy": privacy,
                            "error_message": "",
                            "attempt_count": attempt_n,
                            "published_at": _now_iso(),
                        }
                    )
                    statuses["youtube"] = "published"
                except YouTubeUploadError as exc:
                    err_text = _redact(str(exc), refresh_tok, access_tok)[:300]
                    new_pub_status = "unknown" if exc.uncertain else "failed"
                    storage.upsert_publication(
                        {
                            "run_id": run_id,
                            "user_id": owner_id,
                            "platform": "youtube",
                            "status": new_pub_status,
                            "privacy": privacy,
                            "error_message": err_text,
                            "attempt_count": attempt_n,
                        }
                    )
                    statuses["youtube"] = new_pub_status
                    first_error = first_error or err_text
                except Exception as exc:
                    err_text = _redact(str(exc), refresh_tok, access_tok)[:300]
                    storage.upsert_publication(
                        {
                            "run_id": run_id,
                            "user_id": owner_id,
                            "platform": "youtube",
                            "status": "failed",
                            "privacy": privacy,
                            "error_message": err_text or "YouTube upload failed.",
                            "attempt_count": attempt_n,
                        }
                    )
                    statuses["youtube"] = "failed"
                    first_error = first_error or err_text or "YouTube upload failed."

        vals = list(statuses.values())
        if vals and all(v == "published" for v in vals):
            final_run_status = "COMPLETED"
            final_job_status = "succeeded"
            rc = 0
        elif any(v == "unknown" for v in vals):
            final_run_status = "PUBLISH_UNCERTAIN"
            final_job_status = "failed"
            rc = 1
        else:
            final_run_status = "APPROVED"
            final_job_status = "failed"
            rc = 1

        safe_patch_run(
            storage,
            run_id,
            {
                "status": final_run_status,
                "error_message": "" if rc == 0 else first_error,
                "finished_at": _now_iso(),
            },
            exclude_statuses=("CANCELLED",),
        )
        safe_update_job(
            storage,
            job_id,
            {
                "status": final_job_status,
                "error": "" if rc == 0 else first_error,
                "finished_at": _now_iso(),
                "heartbeat_at": _now_iso(),
            },
            exclude_statuses=("cancelled",),
        )
        log_status(job_id, "publish", final_job_status, stream=out_stream)
        return rc
