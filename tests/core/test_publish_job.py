"""Short focused tests for Part B publish_job (ownership, hash check, double-publish, uncertain)."""
from __future__ import annotations

import hashlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List

from core.settings.crypto import encrypt as fernet_encrypt
from scripts import cleanup, publish_job
from scripts.youtube_upload import YouTubeUploadError


class _FakePublishStorage:
    def __init__(self, mp4_bytes: bytes, master_key: str) -> None:
        self.mp4_bytes = mp4_bytes
        self.runs: Dict[str, Dict[str, Any]] = {}
        self.jobs: Dict[str, Dict[str, Any]] = {}
        self.accounts: Dict[tuple, Dict[str, Any]] = {}
        self.publications: Dict[tuple, Dict[str, Any]] = {}
        self.deleted: List[tuple] = []
        self.master_key = master_key

    def download_object(self, bucket: str, path: str, dest: Path) -> Path:
        Path(dest).write_bytes(self.mp4_bytes)
        return Path(dest)

    def create_signed_url(self, bucket: str, path: str, expires_in: int = 900) -> str:
        return f"https://example.supabase.co/storage/v1/object/sign/{bucket}/{path}?token=fake"

    def get_social_account_row(self, user_id: str, platform: str):
        return self.accounts.get((user_id, platform))

    def list_publications_for_run(self, run_id: str):
        return [dict(v) for (r, _), v in self.publications.items() if r == run_id]

    def upsert_publication(self, payload: Dict[str, Any]):
        key = (payload["run_id"], payload["platform"])
        row = dict(self.publications.get(key, {}))
        row.update(payload)
        self.publications[key] = row
        return row

    def patch_run(self, run_id: str, patch: Dict[str, Any]):
        self.runs[run_id].update(patch)
        return self.runs[run_id]

    def get_run_by_id(self, run_id: str):
        return self.runs.get(run_id)

    def update_job(self, job_id: str, patch: Dict[str, Any]):
        self.jobs[job_id].update(patch)
        return self.jobs[job_id]

    def get_job(self, job_id: str):
        return self.jobs.get(job_id)

    def list_expired_runs(self, field: str, cutoff_iso: str):
        return list(self.runs.values())

    def delete_object(self, bucket: str, path: str) -> bool:
        self.deleted.append((bucket, path))
        return True


def _noop_log(*a: Any, **kw: Any) -> None:
    return None


def _patch_run(storage, run_id, patch, exclude_statuses=("CANCELLED",)):
    return storage.patch_run(run_id, patch)


def _update_job(storage, job_id, patch, exclude_statuses=("cancelled",)):
    return storage.update_job(job_id, patch)


class TestPublishJob(unittest.TestCase):
    def setUp(self) -> None:
        from cryptography.fernet import Fernet

        self.master_key = Fernet.generate_key().decode("utf-8")
        self.owner = "11111111-1111-4111-8111-111111111111"
        self.mp4 = b"\x00\x00\x00\x18ftypmp42" + b"x" * 32
        self.sha = hashlib.sha256(self.mp4).hexdigest()
        self.approval_hash = publish_job.compute_approval_hash(
            video_path=f"{self.owner}/run-1/reel.mp4",
            video_sha256=self.sha,
            title="Test",
            caption="Hello",
            hashtags=["#ai"],
            script_result={"scenes": []},
        )
        self.storage = _FakePublishStorage(self.mp4, self.master_key)
        self.storage.runs["run-1"] = {
            "id": "run-1",
            "user_id": self.owner,
            "status": "APPROVED",
            "platforms": ["instagram", "youtube"],
            "video_path": f"{self.owner}/run-1/reel.mp4",
            "title": "Test",
            "caption": "Hello",
            "hashtags": ["#ai"],
            "script_result": {"scenes": []},
            "qc_report": {"video_sha256": self.sha},
            "approval_hash": self.approval_hash,
            "video_expires_at": "2020-01-01T00:00:00Z",
        }
        self.storage.jobs["job-1"] = {
            "id": "job-1",
            "user_id": self.owner,
            "run_id": "run-1",
            "type": "publish",
            "payload": {"platforms": ["instagram", "youtube"]},
        }
        self.storage.accounts[(self.owner, "instagram")] = {
            "user_id": self.owner,
            "platform": "instagram",
            "external_id": "17841400001",
            "access_token_ciphertext": fernet_encrypt("ig-tok", master_key=self.master_key),
            "status": "connected",
        }
        self.storage.accounts[(self.owner, "youtube")] = {
            "user_id": self.owner,
            "platform": "youtube",
            "external_id": "UC123",
            "refresh_token_ciphertext": fernet_encrypt("yt-ref", master_key=self.master_key),
            "status": "connected",
            "privacy_default": "private",
        }

    def test_refuses_tampered_approval_hash(self) -> None:
        self.storage.runs["run-1"]["caption"] = "Tampered after approval"
        called = False

        def ig_pub(url: str, cap: str) -> str:
            nonlocal called
            called = True
            return "m1"

        rc = publish_job.execute_publish_job(
            job_id="job-1",
            claimed_job=self.storage.jobs["job-1"],
            run=self.storage.runs["run-1"],
            storage=self.storage,
            safe_patch_run=_patch_run,
            safe_update_job=_update_job,
            log_status=_noop_log,
            out_stream=io.StringIO(),
            ig_publisher=ig_pub,
            master_key=self.master_key,
        )
        self.assertEqual(rc, 1)
        self.assertFalse(called)
        self.assertEqual(self.storage.runs["run-1"]["status"], "PENDING_APPROVAL")

    def test_no_double_publish_and_partial_failure_keeps_published(self) -> None:
        ig_calls = 0
        yt_calls = 0

        def ig_pub(url: str, cap: str) -> str:
            nonlocal ig_calls
            ig_calls += 1
            return "ig-media-1"

        def yt_fail(*a: Any, **kw: Any):
            nonlocal yt_calls
            yt_calls += 1
            raise YouTubeUploadError("YouTube down", uncertain=True)

        rc = publish_job.execute_publish_job(
            job_id="job-1",
            claimed_job=self.storage.jobs["job-1"],
            run=self.storage.runs["run-1"],
            storage=self.storage,
            safe_patch_run=_patch_run,
            safe_update_job=_update_job,
            log_status=_noop_log,
            out_stream=io.StringIO(),
            ig_publisher=ig_pub,
            yt_uploader=yt_fail,
            master_key=self.master_key,
        )
        self.assertEqual(rc, 1)
        self.assertEqual(self.storage.publications[("run-1", "instagram")]["status"], "published")
        self.assertEqual(self.storage.publications[("run-1", "youtube")]["status"], "unknown")
        self.assertEqual(self.storage.runs["run-1"]["status"], "PUBLISH_UNCERTAIN")

        # Re-run must NOT call IG (published) or YT (unknown)!
        rc2 = publish_job.execute_publish_job(
            job_id="job-1",
            claimed_job=self.storage.jobs["job-1"],
            run=self.storage.runs["run-1"],
            storage=self.storage,
            safe_patch_run=_patch_run,
            safe_update_job=_update_job,
            log_status=_noop_log,
            out_stream=io.StringIO(),
            ig_publisher=ig_pub,
            yt_uploader=yt_fail,
            master_key=self.master_key,
        )
        self.assertEqual(rc2, 1)
        self.assertEqual(ig_calls, 1)
        self.assertEqual(yt_calls, 1)

    def test_cleanup_keeps_publishing_and_uncertain_videos(self) -> None:
        self.storage.runs["run-1"]["status"] = "PUBLISHING"
        cleanup.run_cleanup(storage=self.storage, dry_run=False)
        self.assertEqual(self.storage.deleted, [])
        self.storage.runs["run-1"]["status"] = "PUBLISH_UNCERTAIN"
        cleanup.run_cleanup(storage=self.storage, dry_run=False)
        self.assertEqual(self.storage.deleted, [])

    def test_mismatched_job_owner_refused(self) -> None:
        self.storage.jobs["job-1"]["user_id"] = "22222222-2222-4222-8222-222222222222"
        rc = publish_job.execute_publish_job(
            job_id="job-1",
            claimed_job=self.storage.jobs["job-1"],
            run=self.storage.runs["run-1"],
            storage=self.storage,
            safe_patch_run=_patch_run,
            safe_update_job=_update_job,
            log_status=_noop_log,
            out_stream=io.StringIO(),
            master_key=self.master_key,
        )
        self.assertEqual(rc, 1)


if __name__ == "__main__":
    unittest.main()
