"""Daily scheduled job: refresh IG tokens (>7d old, unexpired) and collect metrics.

Runs per user independently: if one user's token fails, that account is marked
`reconnect_needed` ("Reconnect needed") and processing continues for all other
users. Missing metrics are always stored as None (SQL NULL), never 0.
Logs only counts and status — never tokens, usernames, captions, or user emails.
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import requests

from core.settings.crypto import decrypt as fernet_decrypt
from core.settings.crypto import encrypt as fernet_encrypt
from scripts.youtube_upload import refresh_google_access_token

IG_GRAPH_HOST = "https://graph.instagram.com"
IG_GRAPH_VERSION = "v26.0"
TOKEN_REFRESH_AGE = timedelta(days=7)


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _parse_iso(raw: Any) -> Optional[datetime]:
    text = str(raw or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _opt_int(value: Any) -> Optional[int]:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _should_refresh_ig_token(account: Dict[str, Any], now: datetime) -> bool:
    expires_at = _parse_iso(account.get("token_expires_at"))
    if expires_at is not None and expires_at <= now:
        return False  # Already expired; cannot refresh.
    refreshed_at = _parse_iso(account.get("token_refreshed_at")) or _parse_iso(account.get("created_at"))
    if refreshed_at is None:
        return True
    return (now - refreshed_at) >= TOKEN_REFRESH_AGE


def refresh_ig_long_lived_token(
    access_token: str,
    *,
    session: Any = None,
    timeout: int = 20,
) -> Tuple[str, int]:
    """Refresh an unexpired Instagram Login long-lived token."""
    http = session or requests
    resp = http.get(
        f"{IG_GRAPH_HOST}/refresh_access_token",
        params={"grant_type": "ig_refresh_token", "access_token": access_token},
        timeout=timeout,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"Instagram token refresh HTTP {resp.status_code}")
    data = resp.json() if resp.content else {}
    new_token = str(data.get("access_token") or "").strip()
    expires_in = int(data.get("expires_in") or 60 * 86400)
    if not new_token:
        raise RuntimeError("Instagram token refresh returned empty token")
    return new_token, expires_in


def _fetch_ig_metrics(
    user_id: str,
    ig_user_id: str,
    access_token: str,
    publications: List[Dict[str, Any]],
    *,
    now: datetime,
    session: Any = None,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    http = session or requests
    base = f"{IG_GRAPH_HOST}/{IG_GRAPH_VERSION}"
    now_iso = now.isoformat()
    today_str = now.date().isoformat()

    # Account snapshot (missing fields stay None).
    acct_resp = http.get(
        f"{base}/{ig_user_id}",
        params={"fields": "followers_count", "access_token": access_token},
        timeout=20,
    )
    if acct_resp.status_code in (401, 403):
        raise RuntimeError("Instagram token rejected")
    followers_count: Optional[int] = None
    if acct_resp.status_code == 200:
        acct_data = acct_resp.json() if acct_resp.content else {}
        followers_count = _opt_int(acct_data.get("followers_count"))

    acct_rows = [
        {
            "user_id": user_id,
            "platform": "instagram",
            "metric_date": today_str,
            "followers_count": followers_count,
            "reach": None,
            "views": None,
            "profile_views": None,
            "fetched_at": now_iso,
        }
    ]

    # Per-post metrics for the user's own published Reels.
    post_rows: List[Dict[str, Any]] = []
    for pub in publications:
        media_id = str(pub.get("external_post_id") or "").strip()
        if not media_id:
            continue
        m_resp = http.get(
            f"{base}/{media_id}/insights",
            params={
                "metric": "views,reach,likes,comments,shares,saved",
                "access_token": access_token,
            },
            timeout=20,
        )
        metrics: Dict[str, Optional[int]] = {
            "views": None,
            "reach": None,
            "likes": None,
            "comments": None,
            "shares": None,
            "saves": None,
        }
        if m_resp.status_code in (401, 403):
            raise RuntimeError("Instagram token rejected")
        if m_resp.status_code == 200:
            payload = m_resp.json() if m_resp.content else {}
            for item in payload.get("data") or []:
                name = str(item.get("name") or "")
                vals = item.get("values") or []
                raw_val = vals[0].get("value") if vals and isinstance(vals[0], dict) else None
                if name == "saved":
                    metrics["saves"] = _opt_int(raw_val)
                elif name in metrics:
                    metrics[name] = _opt_int(raw_val)

        post_rows.append(
            {
                "user_id": user_id,
                "publication_id": pub.get("id"),
                "run_id": pub.get("run_id"),
                "platform": "instagram",
                "external_post_id": media_id,
                "permalink": str(pub.get("permalink") or ""),
                "posted_at": pub.get("published_at"),
                **metrics,
                "fetched_at": now_iso,
            }
        )

    return acct_rows, post_rows


def _fetch_yt_metrics(
    user_id: str,
    channel_id: str,
    access_token: str,
    publications: List[Dict[str, Any]],
    *,
    now: datetime,
    session: Any = None,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    http = session or requests
    now_iso = now.isoformat()
    today_str = now.date().isoformat()
    headers = {"Authorization": f"Bearer {access_token}"}

    ch_resp = http.get(
        "https://www.googleapis.com/youtube/v3/channels",
        params={"part": "statistics", "id": channel_id} if channel_id else {"part": "statistics", "mine": "true"},
        headers=headers,
        timeout=20,
    )
    if ch_resp.status_code in (401, 403):
        raise RuntimeError("YouTube token rejected")
    followers_count: Optional[int] = None
    total_views: Optional[int] = None
    if ch_resp.status_code == 200:
        items = (ch_resp.json() or {}).get("items") or []
        stats = (items[0].get("statistics") or {}) if items else {}
        followers_count = _opt_int(stats.get("subscriberCount"))
        total_views = _opt_int(stats.get("viewCount"))

    acct_rows = [
        {
            "user_id": user_id,
            "platform": "youtube",
            "metric_date": today_str,
            "followers_count": followers_count,
            "reach": None,
            "views": total_views,
            "profile_views": None,
            "fetched_at": now_iso,
        }
    ]

    ids = [str(p.get("external_post_id") or "").strip() for p in publications if p.get("external_post_id")]
    pub_by_id = {str(p.get("external_post_id")): p for p in publications if p.get("external_post_id")}
    post_rows: List[Dict[str, Any]] = []
    if ids:
        v_resp = http.get(
            "https://www.googleapis.com/youtube/v3/videos",
            params={"part": "statistics", "id": ",".join(ids[:50])},
            headers=headers,
            timeout=20,
        )
        if v_resp.status_code == 200:
            for item in (v_resp.json() or {}).get("items") or []:
                vid = str(item.get("id") or "")
                stats = item.get("statistics") or {}
                pub = pub_by_id.get(vid, {})
                post_rows.append(
                    {
                        "user_id": user_id,
                        "publication_id": pub.get("id"),
                        "run_id": pub.get("run_id"),
                        "platform": "youtube",
                        "external_post_id": vid,
                        "permalink": str(pub.get("permalink") or f"https://www.youtube.com/shorts/{vid}"),
                        "posted_at": pub.get("published_at"),
                        "views": _opt_int(stats.get("viewCount")),
                        "likes": _opt_int(stats.get("likeCount")),
                        "comments": _opt_int(stats.get("commentCount")),
                        "shares": None,
                        "saves": None,
                        "reach": None,
                        "fetched_at": now_iso,
                    }
                )
    return acct_rows, post_rows


def run_daily_insights(
    storage: Any,
    *,
    master_key: str,
    google_client_id: str = "",
    google_client_secret: str = "",
    now: Optional[datetime] = None,
    session: Any = None,
) -> Dict[str, int]:
    """Refresh stale IG tokens and collect daily metrics for all connected accounts."""
    ref_now = now or _now_utc()
    counts = {"refreshed": 0, "collected": 0, "reconnect_needed": 0, "errors": 0}
    accounts = storage.list_connected_social_accounts()

    for acct in accounts:
        acct_id = str(acct.get("id") or "").strip()
        user_id = str(acct.get("user_id") or "").strip()
        platform = str(acct.get("platform") or "").strip().lower()
        external_id = str(acct.get("external_id") or "").strip()
        if not acct_id or not user_id or platform not in ("instagram", "youtube"):
            continue

        try:
            if platform == "instagram":
                access_token = fernet_decrypt(
                    str(acct.get("access_token_ciphertext") or ""), master_key=master_key
                )
                if not access_token:
                    raise RuntimeError("Missing Instagram token")
                expires_at = _parse_iso(acct.get("token_expires_at"))
                if expires_at is not None and expires_at <= ref_now:
                    raise RuntimeError("Instagram token expired")

                if _should_refresh_ig_token(acct, ref_now):
                    new_tok, expires_in = refresh_ig_long_lived_token(access_token, session=session)
                    access_token = new_tok
                    storage.update_social_account(
                        acct_id,
                        {
                            "access_token_ciphertext": fernet_encrypt(new_tok, master_key=master_key),
                            "token_expires_at": (ref_now + timedelta(seconds=expires_in)).isoformat(),
                            "token_refreshed_at": ref_now.isoformat(),
                            "last_error": "",
                        },
                    )
                    counts["refreshed"] += 1

                pubs = storage.list_published_publications(user_id, "instagram")
                acct_rows, post_rows = _fetch_ig_metrics(
                    user_id, external_id, access_token, pubs, now=ref_now, session=session
                )
                storage.upsert_account_metrics(acct_rows)
                storage.upsert_post_metrics(post_rows)
                counts["collected"] += 1

            elif platform == "youtube":
                if not google_client_id or not google_client_secret:
                    continue
                refresh_tok = fernet_decrypt(
                    str(acct.get("refresh_token_ciphertext") or ""), master_key=master_key
                )
                if not refresh_tok:
                    raise RuntimeError("Missing YouTube refresh token")
                access_tok = refresh_google_access_token(
                    refresh_tok, google_client_id, google_client_secret, session=session
                )
                pubs = storage.list_published_publications(user_id, "youtube")
                acct_rows, post_rows = _fetch_yt_metrics(
                    user_id, external_id, access_tok, pubs, now=ref_now, session=session
                )
                storage.upsert_account_metrics(acct_rows)
                storage.upsert_post_metrics(post_rows)
                counts["collected"] += 1

        except Exception:
            counts["reconnect_needed"] += 1
            counts["errors"] += 1
            try:
                storage.update_social_account(
                    acct_id,
                    {
                        "status": "reconnect_needed",
                        "last_error": "Reconnect needed",
                    },
                )
            except Exception:
                pass

    return counts


def main() -> int:
    os.environ["IG_AGENT_DISABLE_DOTENV"] = "1"
    supabase_url = os.getenv("SUPABASE_URL", "").strip()
    service_key = os.getenv("SUPABASE_SECRET_KEY", "").strip()
    master_key = os.getenv("SETTINGS_MASTER_KEY", "").strip()
    if not supabase_url or not service_key or not master_key:
        print("daily_insights: skipped (missing SUPABASE_URL/SUPABASE_SECRET_KEY/SETTINGS_MASTER_KEY)")
        return 0
    from core.storage.supabase_rest import SupabaseRESTStorage

    storage = SupabaseRESTStorage(supabase_url, service_key)
    res = run_daily_insights(
        storage,
        master_key=master_key,
        google_client_id=os.getenv("GOOGLE_CLIENT_ID", "").strip(),
        google_client_secret=os.getenv("GOOGLE_CLIENT_SECRET", "").strip(),
    )
    print(
        f"daily_insights: refreshed={res['refreshed']} collected={res['collected']} "
        f"reconnect_needed={res['reconnect_needed']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
