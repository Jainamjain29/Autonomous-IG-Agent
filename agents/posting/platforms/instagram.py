"""Instagram Reel publishing adapter using official Graph API (Instagram Login)."""
from __future__ import annotations

import re
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Optional, Union

import requests

import database as db
import ig_service
from ig_service import IGPublishError
import tunnel
from tunnel import TunnelError
from agents.posting.lock import map_ngrok_error
from core.platforms.base import PublishAdapter, PublishRecord
from core.settings.service import get_social_account


_UNCERTAIN_PUBLISH_PREFIX = "Instagram media_publish outcome uncertain — check Instagram first"
_IG_CREDENTIALS_LOCK = threading.Lock()


@contextmanager
def _scoped_ig_credentials(access_token: str, ig_user_id: str):
    """Temporarily patch ig_service.get_credentials without modifying ig_service.py."""
    with _IG_CREDENTIALS_LOCK:
        orig_get_credentials = ig_service.get_credentials
        ig_service.get_credentials = lambda: (access_token, ig_user_id)
        try:
            yield
        finally:
            ig_service.get_credentials = orig_get_credentials


def _is_uncertain_publish_error(err: IGPublishError) -> bool:
    """Return True when an IGPublishError leaves media_publish outcome uncertain."""
    if err.step != "publish":
        return False
    msg_lower = str(err).lower()
    return (
        bool(err.transient)
        or err.status_code is None
        or err.status_code >= 500
        or "no id" in msg_lower
        or "timeout" in msg_lower
        or "connection" in msg_lower
    )


class InstagramAdapter(PublishAdapter):
    """Publishes Reels to Instagram using ngrok video tunnel and Instagram Graph API.

    Always forces the ngrok + video_url path (publish_reel), completely ignoring any
    PUBLISH_MODE setting in .env or database settings, as resumable upload is not
    supported by Meta on Instagram Login tokens.
    """

    def __init__(
        self,
        *,
        user_id: str = "local",
        db_path: Optional[Union[str, Path]] = None,
        access_token: Optional[str] = None,
        ig_user_id: Optional[str] = None,
        expires_at: Optional[str] = None,
    ):
        super().__init__(platform="instagram")
        self.user_id = (user_id or "").strip() or "local"
        self.db_path = db_path
        self._explicit_access_token = access_token
        self._explicit_ig_user_id = ig_user_id
        self._explicit_expires_at = expires_at

    def _resolve_credentials(self, effective_user_id: str) -> tuple[Optional[str], Optional[str]]:
        if self._explicit_access_token is not None or self._explicit_ig_user_id is not None:
            return self._explicit_access_token, self._explicit_ig_user_id

        acct = get_social_account(
            "instagram",
            user_id=effective_user_id,
            db_path=self.db_path,
        )
        if not acct:
            return None, None
        return acct.get("access_token"), acct.get("account_id")

    def publish(
        self,
        video_path: str,
        text: str,
        dry_run: bool = False,
        user_id: Optional[str] = None,
    ) -> PublishRecord:
        """Publish video to Instagram Reels.

        Enforces character and hashtag limits prior to network calls.
        In dry_run mode, validates configuration without making network or tunnel calls.
        """
        effective_user_id = (user_id if user_id is not None else self.user_id) or "local"

        # 1. Validation before network
        if len(text) > 2200:
            return PublishRecord(
                platform="instagram",
                status="failed",
                error=f"Caption exceeds character limit ({len(text)} > 2200)",
            )

        hashtags = re.findall(r"#\w+", text)
        if len(hashtags) > 30:
            return PublishRecord(
                platform="instagram",
                status="failed",
                error=f"Caption exceeds hashtag limit ({len(hashtags)} > 30)",
            )

        # 2. Check per-user credentials (never falls back to .env for non-local users)
        access_token, ig_user_id = self._resolve_credentials(effective_user_id)
        if not access_token or not ig_user_id:
            err_msg = (
                "Connect Instagram in Accounts"
                if effective_user_id != "local"
                else "Missing credentials: META_ACCESS_TOKEN or IG_USER_ID not configured"
            )
            return PublishRecord(
                platform="instagram",
                status="failed",
                error=err_msg,
            )

        if not access_token.startswith("IGAA"):
            err_msg = (
                "Connect Instagram in Accounts"
                if effective_user_id != "local"
                else "META_ACCESS_TOKEN must start with 'IGAA' (Instagram Login token required)"
            )
            return PublishRecord(
                platform="instagram",
                status="failed",
                error=err_msg,
            )

        # 3. Dry run path
        if dry_run:
            ngrok_token = db.get_setting("NGROK_AUTHTOKEN")
            if not ngrok_token:
                return PublishRecord(
                    platform="instagram",
                    status="failed",
                    error="NGROK_AUTHTOKEN is not configured for publishing tunnel",
                )
            return PublishRecord(
                platform="instagram",
                status="dry_run",
                platform_post_id=None,
                permalink=f"dry_run: {text}",
                error=None,
            )

        # 4. Real publish with ngrok tunnel
        httpd = None
        try:
            ig_service.check_video_file(video_path)

            httpd = tunnel.start_file_server(video_path)
            port = httpd.server_address[1]
            public_url = tunnel.open_tunnel(port)
            video_url = f"{public_url}/{tunnel.url_name(video_path)}"
            tunnel.check_public_url(video_url)

            try:
                with _scoped_ig_credentials(access_token, ig_user_id):
                    media_id = ig_service.publish_reel(video_url=video_url, caption=text, publish=True)
            except (requests.Timeout, requests.ConnectionError) as e:
                step = getattr(e, "step", None)
                if step in ("container", "upload", "poll", "setup"):
                    return PublishRecord(
                        platform="instagram",
                        status="failed",
                        error=f"Instagram publish failed [{step}]: {e}",
                    )
                return PublishRecord(
                    platform="instagram",
                    status="unknown",
                    error=f"{_UNCERTAIN_PUBLISH_PREFIX}: {e}",
                )

            # Fetch permalink
            host, version, base_url = ig_service.get_config()
            permalink: Optional[str] = None
            permalink_err_note: Optional[str] = None
            try:
                res = ig_service._request(
                    "GET",
                    f"{base_url}/{media_id}",
                    access_token,
                    f"GET /{media_id}?fields=permalink",
                    params={"fields": "permalink", "access_token": access_token},
                )
                permalink = res.get("permalink")
            except Exception as e:
                permalink_err_note = f"Published successfully but failed to fetch permalink: {e}"

            return PublishRecord(
                platform="instagram",
                status="published",
                platform_post_id=str(media_id),
                permalink=permalink,
                error=permalink_err_note,
            )

        except IGPublishError as e:
            if _is_uncertain_publish_error(e):
                return PublishRecord(
                    platform="instagram",
                    status="unknown",
                    error=f"{_UNCERTAIN_PUBLISH_PREFIX}: {e}",
                )
            step_str = f" [{e.step}]" if e.step else ""
            err_msg = f"Instagram publish failed{step_str}: {e}"
            return PublishRecord(platform="instagram", status="failed", error=err_msg)

        except TunnelError as e:
            mapped = map_ngrok_error(e)
            if mapped != str(e):
                err_msg = mapped
            else:
                step_str = f" [{e.step}]" if getattr(e, "step", None) else ""
                err_msg = f"Tunnel error{step_str}: {e}"
            return PublishRecord(platform="instagram", status="failed", error=err_msg)

        except Exception as e:
            mapped = map_ngrok_error(e)
            return PublishRecord(platform="instagram", status="failed", error=mapped)

        finally:
            tunnel.stop(httpd)
