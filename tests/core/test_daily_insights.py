"""Focused Part C tests: daily token refresh, reconnect_needed isolation, and NULL missing metrics."""
from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List

from cryptography.fernet import Fernet

from core.settings.crypto import encrypt as fernet_encrypt
from scripts import daily_insights


class _FakeResp:
    def __init__(self, status_code: int, payload: Any) -> None:
        self.status_code = status_code
        self._payload = payload
        self.content = b"ok"

    def json(self) -> Any:
        return self._payload


class _FakeSession:
    def get(self, url: str, params: Any = None, headers: Any = None, timeout: int = 20) -> _FakeResp:
        tok = (params or {}).get("access_token", "")
        if "bad-tok" in tok:
            return _FakeResp(401, {"error": "expired"})
        if "/refresh_access_token" in url:
            return _FakeResp(200, {"access_token": "ig-refreshed-tok", "expires_in": 5184000})
        if "/insights" in url:
            # Omit shares & saved so they must stay None, never 0!
            return _FakeResp(200, {"data": [{"name": "views", "values": [{"value": 120}]}]})
        return _FakeResp(200, {"followers_count": 42})


class _FakeInsightsStorage:
    def __init__(self, accounts: List[Dict[str, Any]], pubs: Dict[str, List[Dict[str, Any]]]) -> None:
        self.accounts = {a["id"]: dict(a) for a in accounts}
        self.pubs = pubs
        self.account_metrics: List[Dict[str, Any]] = []
        self.post_metrics: List[Dict[str, Any]] = []

    def list_connected_social_accounts(self, platform: Any = None):
        return [dict(a) for a in self.accounts.values()]

    def update_social_account(self, account_id: str, patch: Dict[str, Any]):
        self.accounts[account_id].update(patch)
        return self.accounts[account_id]

    def list_published_publications(self, user_id: str, platform: str):
        return self.pubs.get(user_id, [])

    def upsert_account_metrics(self, rows):
        self.account_metrics.extend(rows)

    def upsert_post_metrics(self, rows):
        self.post_metrics.extend(rows)


class TestDailyInsights(unittest.TestCase):
    def test_refreshes_stale_ig_token_isolates_failure_and_keeps_null_metrics(self) -> None:
        key = Fernet.generate_key().decode("utf-8")
        now = datetime(2026, 12, 25, 3, 0, tzinfo=timezone.utc)
        old = (now - timedelta(days=10)).isoformat()
        future = (now + timedelta(days=30)).isoformat()

        storage = _FakeInsightsStorage(
            accounts=[
                {
                    "id": "a-bad",
                    "user_id": "u-bad",
                    "platform": "instagram",
                    "external_id": "1",
                    "access_token_ciphertext": fernet_encrypt("bad-tok", master_key=key),
                    "token_expires_at": future,
                    "token_refreshed_at": old,
                    "status": "connected",
                },
                {
                    "id": "a-good",
                    "user_id": "u-good",
                    "platform": "instagram",
                    "external_id": "2",
                    "access_token_ciphertext": fernet_encrypt("good-tok", master_key=key),
                    "token_expires_at": future,
                    "token_refreshed_at": old,
                    "status": "connected",
                },
            ],
            pubs={
                "u-good": [
                    {
                        "id": "p1",
                        "run_id": "r1",
                        "external_post_id": "m1",
                        "permalink": "https://instagram.com/reel/m1",
                        "published_at": now.isoformat(),
                    }
                ]
            },
        )

        res = daily_insights.run_daily_insights(
            storage, master_key=key, now=now, session=_FakeSession()
        )
        self.assertEqual(res["reconnect_needed"], 1)
        self.assertEqual(res["refreshed"], 1)
        self.assertEqual(res["collected"], 1)
        self.assertEqual(storage.accounts["a-bad"]["status"], "reconnect_needed")
        self.assertEqual(storage.accounts["a-good"]["status"], "connected")
        self.assertEqual(len(storage.post_metrics), 1)
        self.assertEqual(storage.post_metrics[0]["views"], 120)
        self.assertIsNone(storage.post_metrics[0]["shares"])
        self.assertIsNone(storage.post_metrics[0]["saves"])


if __name__ == "__main__":
    unittest.main()
