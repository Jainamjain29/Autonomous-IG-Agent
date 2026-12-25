"""Plain-HTTP YouTube resumable video uploader (no Google SDK required).

Uses a user's OAuth refresh token plus the app's GOOGLE_CLIENT_ID /
GOOGLE_CLIENT_SECRET to mint a short-lived access token, then uploads an MP4
via the YouTube Data API v3 resumable upload protocol.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, List, Optional, Tuple

import requests

GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
YOUTUBE_RESUMABLE_UPLOAD_URL = (
    "https://www.googleapis.com/upload/youtube/v3/videos"
    "?uploadType=resumable&part=snippet,status"
)
DEFAULT_PRIVACY = "private"
VALID_PRIVACY = ("private", "unlisted", "public")


class YouTubeUploadError(RuntimeError):
    """Raised when a YouTube upload fails.

    `uncertain=True` means the video bytes were sent and the final response
    timed out, dropped, or returned 5xx — the video may already be live on
    YouTube and must NOT be retried automatically.
    """

    def __init__(self, message: str, *, uncertain: bool = False) -> None:
        super().__init__(message)
        self.uncertain = uncertain


def refresh_google_access_token(
    refresh_token: str,
    client_id: str,
    client_secret: str,
    *,
    session: Any = None,
    timeout: int = 30,
) -> str:
    """Exchange a Google OAuth refresh token for a short-lived access token."""
    if not refresh_token or not client_id or not client_secret:
        raise YouTubeUploadError("YouTube credentials are incomplete.")
    http = session or requests
    try:
        resp = http.post(
            GOOGLE_TOKEN_URL,
            data={
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": client_id,
                "client_secret": client_secret,
            },
            timeout=timeout,
        )
    except requests.RequestException as exc:
        raise YouTubeUploadError(
            f"Could not refresh YouTube token: {type(exc).__name__}",
            uncertain=False,
        ) from None
    if resp.status_code != 200:
        raise YouTubeUploadError(
            f"YouTube token refresh failed (HTTP {resp.status_code}). Reconnect YouTube.",
            uncertain=False,
        )
    payload = resp.json() if resp.content else {}
    token = str(payload.get("access_token") or "").strip()
    if not token:
        raise YouTubeUploadError("YouTube token refresh returned no access token.")
    return token


def upload_youtube_short(
    video_path: Path,
    *,
    access_token: str,
    title: str,
    description: str,
    tags: Optional[List[str]] = None,
    privacy: str = DEFAULT_PRIVACY,
    session: Any = None,
    timeout: int = 120,
) -> Tuple[str, str]:
    """Upload an MP4 via YouTube Data API v3 resumable upload.

    Returns `(video_id, permalink)`.
    """
    path = Path(video_path)
    if not path.is_file():
        raise YouTubeUploadError("Video file not found for YouTube upload.")
    safe_privacy = privacy if privacy in VALID_PRIVACY else DEFAULT_PRIVACY
    clean_title = (title or "StreamOvate Reel").strip()[:100]
    clean_desc = (description or "").strip()[:5000]
    clean_tags = [str(t).lstrip("#").strip() for t in (tags or []) if str(t).strip()][:15]
    file_bytes = path.read_bytes()
    http = session or requests

    # Step 1: start resumable upload session (safe before bytes are sent).
    metadata = {
        "snippet": {
            "title": clean_title,
            "description": clean_desc,
            "tags": clean_tags,
            "categoryId": "22",
        },
        "status": {
            "privacyStatus": safe_privacy,
            "selfDeclaredMadeForKids": False,
        },
    }
    try:
        init_resp = http.post(
            YOUTUBE_RESUMABLE_UPLOAD_URL,
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json; charset=UTF-8",
                "X-Upload-Content-Length": str(len(file_bytes)),
                "X-Upload-Content-Type": "video/mp4",
            },
            json=metadata,
            timeout=30,
        )
    except requests.RequestException as exc:
        raise YouTubeUploadError(
            f"YouTube upload start failed: {type(exc).__name__}",
            uncertain=False,
        ) from None
    if init_resp.status_code not in (200, 201):
        raise YouTubeUploadError(
            f"YouTube rejected upload start (HTTP {init_resp.status_code}).",
            uncertain=False,
        )
    upload_url = (
        init_resp.headers.get("Location")
        or init_resp.headers.get("location")
        or ""
    ).strip()
    if not upload_url.startswith("https://"):
        raise YouTubeUploadError("YouTube did not return a valid upload URL.")

    # Step 2: upload video bytes. Timeouts / 5xx here are UNCERTAIN.
    try:
        put_resp = http.put(
            upload_url,
            headers={
                "Content-Type": "video/mp4",
                "Content-Length": str(len(file_bytes)),
            },
            data=file_bytes,
            timeout=timeout,
        )
    except requests.RequestException:
        raise YouTubeUploadError(
            "YouTube upload timed out or lost connection. Check your channel before retrying.",
            uncertain=True,
        ) from None

    if put_resp.status_code >= 500:
        raise YouTubeUploadError(
            f"YouTube returned HTTP {put_resp.status_code} during upload. Check your channel before retrying.",
            uncertain=True,
        )
    if put_resp.status_code not in (200, 201):
        raise YouTubeUploadError(
            f"YouTube upload failed (HTTP {put_resp.status_code}).",
            uncertain=False,
        )
    payload = put_resp.json() if put_resp.content else {}
    video_id = str(payload.get("id") or "").strip()
    if not video_id:
        raise YouTubeUploadError(
            "YouTube returned no video id. Check your channel before retrying.",
            uncertain=True,
        )
    return video_id, f"https://www.youtube.com/shorts/{video_id}"
