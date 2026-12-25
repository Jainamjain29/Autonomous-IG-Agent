"""Offline unit tests for scripts/worker.py, scripts/cleanup.py, and GitHub workflows."""
from __future__ import annotations

import hashlib
import io
import json
import os
import tarfile
import tempfile
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from unittest import mock

import yaml

from core.storage import get_storage, set_default_storage
from scripts import cleanup, worker

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"


class FakeSupabaseStorage:
    """In-memory mock matching SupabaseRESTStorage methods used by worker and cleanup."""

    def __init__(
        self,
        *,
        jobs: Optional[Dict[str, Dict[str, Any]]] = None,
        runs: Optional[Dict[str, Dict[str, Any]]] = None,
        run_characters: Optional[Dict[str, List[Dict[str, Any]]]] = None,
        objects: Optional[Dict[Tuple[str, str], bytes]] = None,
        bucket_usage: Optional[Dict[str, int]] = None,
    ) -> None:
        self.jobs: Dict[str, Dict[str, Any]] = {k: dict(v) for k, v in (jobs or {}).items()}
        self.runs: Dict[str, Dict[str, Any]] = {k: dict(v) for k, v in (runs or {}).items()}
        self.run_characters: Dict[str, List[Dict[str, Any]]] = {
            k: [dict(c) for c in v] for k, v in (run_characters or {}).items()
        }
        self.objects: Dict[Tuple[str, str], bytes] = dict(objects or {})
        self.bucket_usage: Dict[str, int] = dict(bucket_usage or {})
        self.uploads: List[Tuple[str, str, str, bool]] = []
        self.deletes: List[Tuple[str, str]] = []
        self.run_patches: List[Tuple[str, Dict[str, Any]]] = []
        self.job_updates: List[Tuple[str, Dict[str, Any]]] = []
        self.claim_calls: List[str] = []

    def claim_job(self, job_id: str) -> Optional[Dict[str, Any]]:
        self.claim_calls.append(job_id)
        job = self.jobs.get(job_id)
        if not job or job.get("status") != "queued":
            return None
        job["status"] = "running"
        return dict(job)

    def get_job(self, job_id: str) -> Optional[Dict[str, Any]]:
        job = self.jobs.get(job_id)
        return dict(job) if job is not None else None

    def update_job(self, job_id: str, patch: Dict[str, Any]) -> None:
        self.job_updates.append((job_id, dict(patch)))
        if job_id in self.jobs:
            self.jobs[job_id].update(patch)

    def update_job_if_not_status(
        self,
        job_id: str,
        excluded_statuses: Any,
        patch: Dict[str, Any],
    ) -> Optional[Dict[str, Any]]:
        job = self.jobs.get(job_id)
        if job is None:
            return None
        cur = str(job.get("status") or "").lower()
        if cur in {str(s).lower() for s in excluded_statuses}:
            return None
        self.job_updates.append((job_id, dict(patch)))
        job.update(patch)
        return dict(job)

    def get_run_by_id(self, run_id: str) -> Optional[Dict[str, Any]]:
        run = self.runs.get(run_id)
        return dict(run) if run is not None else None

    def patch_run(self, run_id: str, patch: Dict[str, Any]) -> None:
        self.run_patches.append((run_id, dict(patch)))
        if run_id in self.runs:
            self.runs[run_id].update(patch)

    def patch_run_if_not_status(
        self,
        run_id: str,
        excluded_statuses: Any,
        patch: Dict[str, Any],
    ) -> Optional[Dict[str, Any]]:
        run = self.runs.get(run_id)
        if run is None:
            return None
        cur = str(run.get("status") or "").upper()
        if cur in {str(s).upper() for s in excluded_statuses}:
            return None
        self.run_patches.append((run_id, dict(patch)))
        run.update(patch)
        return dict(run)

    def get_run_characters(self, run_id: str) -> List[Dict[str, Any]]:
        return [dict(c) for c in self.run_characters.get(run_id, [])]

    def list_expired_runs(self, field: str, cutoff_iso: str) -> List[Dict[str, Any]]:
        cutoff = datetime.fromisoformat(cutoff_iso.replace("Z", "+00:00"))
        results: List[Dict[str, Any]] = []
        for run in self.runs.values():
            raw = run.get(field)
            if not raw:
                continue
            dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
            if dt <= cutoff:
                results.append(dict(run))
        return results

    def download_object(self, bucket: str, path: str, dest: str) -> bool:
        key = (bucket, path)
        if key not in self.objects:
            raise FileNotFoundError(f"Object not found: {bucket}/{path}")
        dest_path = Path(dest)
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        dest_path.write_bytes(self.objects[key])
        return True

    def upload_object(
        self,
        bucket: str,
        path: str,
        src: str,
        content_type: str = "application/octet-stream",
        upsert: bool = True,
    ) -> None:
        data = Path(src).read_bytes()
        self.objects[(bucket, path)] = data
        self.uploads.append((bucket, path, content_type, upsert))

    def delete_object(self, bucket: str, path: str) -> None:
        self.deletes.append((bucket, path))
        self.objects.pop((bucket, path), None)

    def list_objects(self, bucket: str, prefix: str = "") -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for (b, p), data in self.objects.items():
            if b == bucket and p.startswith(prefix):
                out.append({"name": p, "metadata": {"size": len(data)}})
        return out

    def get_bucket_usage_bytes(self, bucket: str) -> int:
        if bucket in self.bucket_usage:
            return self.bucket_usage[bucket]
        return sum(len(data) for (b, _), data in self.objects.items() if b == bucket)


def _make_tar_gz(files: Dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, content in files.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(content)
            tf.addfile(info, io.BytesIO(content))
    return buf.getvalue()


def _parse_iso(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(timezone.utc)


class WorkerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_root = Path(self._tmp.name)
        self._prev_storage = get_storage()
        set_default_storage(None)

    def tearDown(self) -> None:
        set_default_storage(None)
        self._tmp.cleanup()

    def test_successful_run_uploads_artifacts_and_sets_retention(self) -> None:
        job_id = "job-1111-aaaa"
        run_id = "run-2222-bbbb"
        owner_id = "user-9999-cccc"
        mp4_bytes = b"\x00\x00\x00\x18ftypmp42FAKE_VIDEO_DATA"
        expected_sha = hashlib.sha256(mp4_bytes).hexdigest()

        storage = FakeSupabaseStorage(
            jobs={job_id: {"id": job_id, "run_id": run_id, "user_id": owner_id, "status": "queued"}},
            runs={
                run_id: {
                    "id": run_id,
                    "user_id": owner_id,
                    "mode": "topic",
                    "topic": "Five quiet productivity habits",
                    "platforms": ["instagram"],
                    "video_engine": "ai_code",
                    "voice": "en-IN-PrabhatNeural",
                    "status": "QUEUED",
                }
            },
        )

        called: Dict[str, Any] = {}

        def fake_execute_run(rid: str, base_dir: Path, user_id: str) -> str:
            called["fn"] = "execute_run"
            called["user_id"] = user_id
            # Verify default storage was wired to worker proxy wrapping storage.
            active_storage = get_storage()
            run_dir = Path(base_dir) / rid
            active_storage.update_stage_status(run_dir, "content", "running")
            (run_dir / "content").mkdir(parents=True, exist_ok=True)
            plan = {
                "title": "Quiet Habits",
                "caption": "Try these five calm routines.",
                "hashtags": ["#focus", "#habits"],
                "script": "Full script here.",
                "scenes": [],
            }
            (run_dir / "content" / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
            active_storage.update_stage_status(run_dir, "content", "ok", summary="Done")

            (run_dir / "video_gen").mkdir(parents=True, exist_ok=True)
            (run_dir / "video_gen" / "clips.json").write_text("{}", encoding="utf-8")
            (run_dir / "video_gen" / "frames").mkdir(parents=True, exist_ok=True)
            (run_dir / "video_gen" / "frames" / "huge_raw.png").write_bytes(b"RAW" * 100)

            (run_dir / "sync_merge").mkdir(parents=True, exist_ok=True)
            final_mp4 = run_dir / "sync_merge" / "final.mp4"
            final_mp4.write_bytes(mp4_bytes)
            (run_dir / "sync_merge" / "output.json").write_text(
                json.dumps({"video_path": "sync_merge/final.mp4"}), encoding="utf-8"
            )
            active_storage.update_stage_status(run_dir, "sync_merge", "ok")

            (run_dir / "qc").mkdir(parents=True, exist_ok=True)
            (run_dir / "qc" / "report.json").write_text(
                json.dumps({"passed": True, "checks": []}), encoding="utf-8"
            )
            active_storage.update_stage_status(run_dir, "qc", "ok")

            meta = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
            meta["status"] = "PENDING_APPROVAL"
            meta["stages"]["content"]["status"] = "ok"
            meta["stages"]["video_gen"]["status"] = "ok"
            meta["stages"]["sync_merge"]["status"] = "ok"
            meta["stages"]["qc"]["status"] = "ok"
            (run_dir / "run.json").write_text(json.dumps(meta), encoding="utf-8")
            return rid

        fake_pipeline = types.SimpleNamespace(
            execute_run=fake_execute_run,
            resume_run=lambda *a, **kw: self.fail("Should not call resume_run on fresh run"),
        )

        def fake_thumb(video_path: Path, thumb_path: Path) -> Path:
            thumb_path.write_bytes(b"\xff\xd8\xff\xe0FAKEJPEG")
            return thumb_path

        log_buf = io.StringIO()
        before = datetime.now(timezone.utc)
        with mock.patch.object(worker, "_extract_thumbnail", side_effect=fake_thumb):
            rc = worker.run_worker(
                job_id,
                storage=storage,
                pipeline_module=fake_pipeline,
                temp_root=self.tmp_root,
                heartbeat_interval_s=30.0,
                log_stream=log_buf,
            )
        after = datetime.now(timezone.utc)

        self.assertEqual(rc, 0)
        self.assertEqual(called["fn"], "execute_run")
        self.assertEqual(called["user_id"], owner_id)
        self.assertEqual(os.environ.get("IG_AGENT_DISABLE_DOTENV"), "1")

        # Temp directory must always be cleaned up.
        self.assertFalse((self.tmp_root / f"ig_worker_{job_id}").exists())

        # Check uploaded objects.
        self.assertIn(("reels", f"{owner_id}/{run_id}/reel.mp4"), storage.objects)
        self.assertIn(("reels", f"{owner_id}/{run_id}/thumb.jpg"), storage.objects)
        self.assertIn(("work", f"{owner_id}/{run_id}/work.tar.gz"), storage.objects)

        # Ensure raw frames dir was excluded from work archive while clips.json stayed.
        archive_bytes = storage.objects[("work", f"{owner_id}/{run_id}/work.tar.gz")]
        with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:gz") as tf:
            names = tf.getnames()
        self.assertIn("run.json", names)
        self.assertIn("content/plan.json", names)
        self.assertIn("video_gen/clips.json", names)
        self.assertFalse(any("frames/" in n for n in names))

        # Check run row patch.
        run = storage.runs[run_id]
        self.assertEqual(run["status"], "PENDING_APPROVAL")
        self.assertEqual(run["video_path"], f"{owner_id}/{run_id}/reel.mp4")
        self.assertEqual(run["thumbnail_path"], f"{owner_id}/{run_id}/thumb.jpg")
        self.assertEqual(run["work_path"], f"{owner_id}/{run_id}/work.tar.gz")
        self.assertEqual(run["title"], "Quiet Habits")
        self.assertEqual(run["caption"], "Try these five calm routines.")
        self.assertEqual(run["hashtags"], ["#focus", "#habits"])
        self.assertEqual(run["script_result"], "Full script here.")
        self.assertEqual(run["error_message"], "")
        self.assertEqual(run["qc_report"]["video_sha256"], expected_sha)
        self.assertEqual(run["stages"]["content"]["label"], "Content & Script")
        self.assertEqual(run["stages"]["video_gen"]["label"], "Generating Video")
        self.assertEqual(run["stages"]["sync_merge"]["label"], "Voice & Subtitles")
        self.assertEqual(run["stages"]["qc"]["label"], "Quality Check")

        work_exp = _parse_iso(run["work_expires_at"])
        video_exp = _parse_iso(run["video_expires_at"])
        self.assertGreaterEqual(work_exp, before + timedelta(days=7) - timedelta(seconds=2))
        self.assertLessEqual(work_exp, after + timedelta(days=7) + timedelta(seconds=2))
        self.assertGreaterEqual(video_exp, before + timedelta(days=30) - timedelta(seconds=2))
        self.assertLessEqual(video_exp, after + timedelta(days=30) + timedelta(seconds=2))

        self.assertEqual(storage.jobs[job_id]["status"], "succeeded")

    def test_already_claimed_job_exits_cleanly_without_running_pipeline(self) -> None:
        job_id = "job-already-claimed"
        storage = FakeSupabaseStorage(
            jobs={job_id: {"id": job_id, "run_id": "run-x", "status": "running"}}
        )
        fake_pipeline = types.SimpleNamespace(
            execute_run=lambda *a, **kw: self.fail("Pipeline must not run"),
            resume_run=lambda *a, **kw: self.fail("Pipeline must not run"),
        )
        log_buf = io.StringIO()
        rc = worker.run_worker(
            job_id,
            storage=storage,
            pipeline_module=fake_pipeline,
            temp_root=self.tmp_root,
            log_stream=log_buf,
        )
        self.assertEqual(rc, 0)
        self.assertIn(f"job={job_id} stage=claim status=skipped", log_buf.getvalue())

    def test_resume_downloads_prior_work_archive_and_calls_resume_run(self) -> None:
        job_id = "job-resume-1"
        run_id = "run-resume-1"
        owner_id = "user-resume-1"

        prior_run_json = json.dumps(
            {
                "run_id": run_id,
                "user_id": owner_id,
                "status": "WAITING_FOR_QUOTA",
                "stages": {
                    "content": {"status": "ok"},
                    "video_gen": {"status": "waiting_for_quota"},
                },
            }
        ).encode("utf-8")
        archive = _make_tar_gz(
            {
                "run.json": prior_run_json,
                "content/plan.json": json.dumps({"title": "Resumed Reel", "caption": "Hi", "hashtags": []}).encode("utf-8"),
                "video_gen/scene_0.mp4": b"SCENE0",
            }
        )

        storage = FakeSupabaseStorage(
            jobs={job_id: {"id": job_id, "run_id": run_id, "user_id": owner_id, "status": "queued"}},
            runs={
                run_id: {
                    "id": run_id,
                    "user_id": owner_id,
                    "mode": "topic",
                    "topic": "Resume test",
                    "work_path": f"{owner_id}/{run_id}/work.tar.gz",
                    "status": "WAITING_FOR_QUOTA",
                }
            },
            objects={("work", f"{owner_id}/{run_id}/work.tar.gz"): archive},
        )

        seen: Dict[str, Any] = {}

        def fake_resume_run(rid: str, base_dir: Path, user_id: str) -> str:
            run_dir = Path(base_dir) / rid
            seen["scene_exists"] = (run_dir / "video_gen" / "scene_0.mp4").is_file()
            seen["user_id"] = user_id
            meta = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
            meta["status"] = "PENDING_APPROVAL"
            (run_dir / "run.json").write_text(json.dumps(meta), encoding="utf-8")
            return rid

        fake_pipeline = types.SimpleNamespace(
            execute_run=lambda *a, **kw: self.fail("Should call resume_run"),
            resume_run=fake_resume_run,
        )

        log_buf = io.StringIO()
        rc = worker.run_worker(
            job_id,
            storage=storage,
            pipeline_module=fake_pipeline,
            temp_root=self.tmp_root,
            log_stream=log_buf,
        )
        self.assertEqual(rc, 0)
        self.assertTrue(seen["scene_exists"])
        self.assertEqual(seen["user_id"], owner_id)
        self.assertEqual(storage.runs[run_id]["status"], "PENDING_APPROVAL")

    def test_waiting_for_quota_saves_work_archive_and_reset_time(self) -> None:
        job_id = "job-quota-1"
        run_id = "run-quota-1"
        owner_id = "user-quota-1"
        reset_at = "2026-12-25T08:00:00+00:00"

        storage = FakeSupabaseStorage(
            jobs={job_id: {"id": job_id, "run_id": run_id, "user_id": owner_id, "status": "queued"}},
            runs={
                run_id: {
                    "id": run_id,
                    "user_id": owner_id,
                    "mode": "topic",
                    "topic": "Quota test",
                    "status": "QUEUED",
                }
            },
        )

        def fake_execute_run(rid: str, base_dir: Path, user_id: str) -> str:
            run_dir = Path(base_dir) / rid
            (run_dir / "content").mkdir(parents=True, exist_ok=True)
            (run_dir / "content" / "plan.json").write_text('{"title":"T"}', encoding="utf-8")
            meta = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
            meta["status"] = "WAITING_FOR_QUOTA"
            meta["quota_reset_at"] = reset_at
            meta["error"] = "Daily quota reached for key AIzaSyFAKEKEY12345678901234567890"
            (run_dir / "run.json").write_text(json.dumps(meta), encoding="utf-8")
            return rid

        fake_pipeline = types.SimpleNamespace(execute_run=fake_execute_run)
        log_buf = io.StringIO()
        rc = worker.run_worker(
            job_id,
            storage=storage,
            pipeline_module=fake_pipeline,
            temp_root=self.tmp_root,
            log_stream=log_buf,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(storage.runs[run_id]["status"], "WAITING_FOR_QUOTA")
        self.assertEqual(storage.runs[run_id]["quota_reset_at"], reset_at)
        self.assertIn(("work", f"{owner_id}/{run_id}/work.tar.gz"), storage.objects)
        self.assertEqual(storage.jobs[job_id]["status"], "waiting_for_quota")
        self.assertNotIn("AIzaSyFAKEKEY", storage.runs[run_id]["error_message"])
        self.assertNotIn("AIzaSyFAKEKEY", log_buf.getvalue())

    def test_public_log_safety_never_leaks_sensitive_values(self) -> None:
        job_id = "job-safe-99"
        run_id = "run-safe-99"
        owner_id = "user-safe-99"

        secrets = [
            "TOP_SECRET_TOPIC_XYZ123",
            "CONFIDENTIAL_SCRIPT_BODY_456",
            "PRIVATE_CAPTION_TEXT_789",
            "alice.secret@example.com",
            "AIzaSySUPERSECRETKEY000111222333444",
            "sk-proj-SUPERSECRET999888777666555444",
            "sb_secret_ABC123DEF456GHI789",
            "https://demo.supabase.co/storage/v1/object/sign/reels/u/r.mp4?token=SIGNED_TOKEN_999",
        ]

        storage = FakeSupabaseStorage(
            jobs={job_id: {"id": job_id, "run_id": run_id, "user_id": owner_id, "status": "queued"}},
            runs={
                run_id: {
                    "id": run_id,
                    "user_id": owner_id,
                    "mode": "script",
                    "topic": secrets[0],
                    "script": secrets[1],
                    "status": "QUEUED",
                }
            },
        )

        def noisy_failing_execute(rid: str, base_dir: Path, user_id: str) -> str:
            for item in secrets:
                print(f"debug leak: {item}")
            raise RuntimeError(" | ".join(secrets))

        fake_pipeline = types.SimpleNamespace(execute_run=noisy_failing_execute)
        log_buf = io.StringIO()
        stderr_buf = io.StringIO()
        with mock.patch("sys.stderr", stderr_buf):
            rc = worker.run_worker(
                job_id,
                storage=storage,
                pipeline_module=fake_pipeline,
                temp_root=self.tmp_root,
                log_stream=log_buf,
            )

        self.assertEqual(rc, 1)
        combined_logs = log_buf.getvalue() + stderr_buf.getvalue()
        for item in secrets:
            self.assertNotIn(item, combined_logs, f"Secret leaked to public log: {item}")

        # Verify persisted errors are also sanitized for API keys, emails, and signed URLs.
        stored_err = storage.runs[run_id]["error_message"]
        job_err = storage.jobs[job_id]["error"]
        for leaked in (
            "alice.secret@example.com",
            "AIzaSySUPERSECRETKEY",
            "sk-proj-SUPERSECRET",
            "sb_secret_ABC123",
            "SIGNED_TOKEN_999",
        ):
            self.assertNotIn(leaked, stored_err)
            self.assertNotIn(leaked, job_err)

    def test_character_snapshot_preferred_and_fallback_used_when_empty(self) -> None:
        job_id = "job-char-1"
        run_id = "run-char-1"
        owner_id = "user-char-1"
        storage = FakeSupabaseStorage(
            jobs={job_id: {"id": job_id, "run_id": run_id, "user_id": owner_id, "status": "queued"}},
            runs={
                run_id: {
                    "id": run_id,
                    "user_id": owner_id,
                    "mode": "character",
                    "character_snapshot": [
                        {"name": "Frozen", "image_path": f"{owner_id}/chars/frozen.png", "description": "Frozen desc"}
                    ],
                }
            },
            run_characters={
                run_id: [
                    {"name": "Live", "image_path": f"{owner_id}/chars/live.png", "description": "Live desc"}
                ]
            },
            objects={
                ("uploads", f"{owner_id}/chars/frozen.png"): b"FROZEN_PNG",
                ("uploads", f"{owner_id}/chars/live.png"): b"LIVE_PNG",
            },
        )
        captured: Dict[str, Any] = {}

        def fake_exec(rid: str, base_dir: Path, user_id: str) -> str:
            meta = json.loads((Path(base_dir) / rid / "run.json").read_text(encoding="utf-8"))
            captured["spec"] = meta["spec"]
            meta["status"] = "PENDING_APPROVAL"
            (Path(base_dir) / rid / "run.json").write_text(json.dumps(meta), encoding="utf-8")
            return rid

        rc = worker.run_worker(
            job_id,
            storage=storage,
            pipeline_module=types.SimpleNamespace(execute_run=fake_exec),
            temp_root=self.tmp_root,
            log_stream=io.StringIO(),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(captured["spec"]["character_text"], "Frozen desc")
        self.assertEqual(captured["spec"]["characters"][0]["name"], "Frozen")
        self.assertTrue(captured["spec"]["characters"][0]["images"][0]["path"].endswith("char_0.png"))

        # Fallback when snapshot empty (fresh run without prior work archive, multi-image shape)
        job_id_2 = "job-char-2"
        run_id_2 = "run-char-2"
        storage.jobs[job_id_2] = {"id": job_id_2, "run_id": run_id_2, "user_id": owner_id, "status": "queued"}
        storage.runs[run_id_2] = {
            "id": run_id_2,
            "user_id": owner_id,
            "mode": "character",
            "character_snapshot": [],
        }
        storage.run_characters[run_id_2] = [
            {
                "id": "char-live-id",
                "name": "Live",
                "description": "Live desc",
                "images": [
                    {"label": "Front", "path": f"{owner_id}/chars/live.png", "mime_type": "image/png", "sort_order": 0}
                ],
            }
        ]
        rc2 = worker.run_worker(
            job_id_2,
            storage=storage,
            pipeline_module=types.SimpleNamespace(execute_run=fake_exec),
            temp_root=self.tmp_root,
            log_stream=io.StringIO(),
        )
        self.assertEqual(rc2, 0)
        self.assertEqual(captured["spec"]["character_text"], "Live desc")
        self.assertEqual(captured["spec"]["characters"][0]["name"], "Live")
        self.assertEqual(captured["spec"]["characters"][0]["images"][0]["label"], "Front")
        self.assertTrue(captured["spec"]["characters"][0]["images"][0]["path"].endswith("char_0_img_0.png"))

    def test_refuses_local_owner(self) -> None:
        job_id = "job-local"
        run_id = "run-local"
        storage = FakeSupabaseStorage(
            jobs={job_id: {"id": job_id, "run_id": run_id, "user_id": "local", "status": "queued"}},
            runs={run_id: {"id": run_id, "user_id": "local", "mode": "topic"}},
        )
        rc = worker.run_worker(
            job_id,
            storage=storage,
            pipeline_module=types.SimpleNamespace(
                execute_run=lambda *a, **kw: self.fail("Must refuse local owner")
            ),
            temp_root=self.tmp_root,
            log_stream=io.StringIO(),
        )
        self.assertEqual(rc, 1)
        self.assertEqual(storage.jobs[job_id]["status"], "failed")

    def test_cancellation_stops_between_stages(self) -> None:
        job_id = "job-cancel-1"
        run_id = "run-cancel-1"
        owner_id = "user-cancel-1"
        storage = FakeSupabaseStorage(
            jobs={job_id: {"id": job_id, "run_id": run_id, "user_id": owner_id, "status": "queued"}},
            runs={run_id: {"id": run_id, "user_id": owner_id, "mode": "topic"}},
        )
        stages_run: List[str] = []

        def fake_exec(rid: str, base_dir: Path, user_id: str) -> str:
            proxy = get_storage()
            run_dir = Path(base_dir) / rid
            proxy.update_stage_status(run_dir, "content", "running")
            stages_run.append("content")
            (run_dir / "content").mkdir(parents=True, exist_ok=True)
            (run_dir / "content" / "plan.json").write_text("{}", encoding="utf-8")
            # User clicks Cancel while content stage is running.
            storage.jobs[job_id]["status"] = "cancelled"
            proxy.update_stage_status(run_dir, "content", "ok")
            stages_run.append("video_gen")
            return rid

        rc = worker.run_worker(
            job_id,
            storage=storage,
            pipeline_module=types.SimpleNamespace(execute_run=fake_exec),
            temp_root=self.tmp_root,
            log_stream=io.StringIO(),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(stages_run, ["content"])
        self.assertEqual(storage.jobs[job_id]["status"], "cancelled")
        self.assertEqual(storage.runs[run_id]["status"], "CANCELLED")
        self.assertIn(("work", f"{owner_id}/{run_id}/work.tar.gz"), storage.objects)


class CleanupTests(unittest.TestCase):
    def test_cleanup_deletes_expired_and_skips_unexpired_without_leaking_ids(self) -> None:
        now = datetime(2026, 12, 24, 12, 0, 0, tzinfo=timezone.utc)
        storage = FakeSupabaseStorage(
            runs={
                "run-work-expired": {
                    "id": "run-work-expired",
                    "user_id": "uid-secret-alpha",
                    "work_path": "uid-secret-alpha/run-work-expired/work.tar.gz",
                    "work_expires_at": (now - timedelta(hours=1)).isoformat(),
                    "video_path": "uid-secret-alpha/run-work-expired/reel.mp4",
                    "thumbnail_path": "uid-secret-alpha/run-work-expired/thumb.jpg",
                    "video_expires_at": (now + timedelta(days=10)).isoformat(),
                },
                "run-video-expired": {
                    "id": "run-video-expired",
                    "user_id": "uid-secret-beta",
                    "work_path": None,
                    "work_expires_at": (now - timedelta(days=20)).isoformat(),
                    "video_path": "uid-secret-beta/run-video-expired/reel.mp4",
                    "thumbnail_path": "uid-secret-beta/run-video-expired/thumb.jpg",
                    "video_expires_at": (now - timedelta(minutes=5)).isoformat(),
                },
                "run-fresh": {
                    "id": "run-fresh",
                    "user_id": "uid-secret-gamma",
                    "work_path": "uid-secret-gamma/run-fresh/work.tar.gz",
                    "work_expires_at": (now + timedelta(days=5)).isoformat(),
                    "video_path": "uid-secret-gamma/run-fresh/reel.mp4",
                    "thumbnail_path": "uid-secret-gamma/run-fresh/thumb.jpg",
                    "video_expires_at": (now + timedelta(days=25)).isoformat(),
                },
            },
            objects={
                ("work", "uid-secret-alpha/run-work-expired/work.tar.gz"): b"W1",
                ("reels", "uid-secret-alpha/run-work-expired/reel.mp4"): b"V1",
                ("reels", "uid-secret-alpha/run-work-expired/thumb.jpg"): b"T1",
                ("reels", "uid-secret-beta/run-video-expired/reel.mp4"): b"V2",
                ("reels", "uid-secret-beta/run-video-expired/thumb.jpg"): b"T2",
                ("work", "uid-secret-gamma/run-fresh/work.tar.gz"): b"W3",
                ("reels", "uid-secret-gamma/run-fresh/reel.mp4"): b"V3",
            },
            bucket_usage={
                "uploads": 100 * 1_048_576,
                "reels": 700 * 1_048_576,
                "work": 100 * 1_048_576,
            },
        )

        # Dry run first: nothing deleted or patched.
        dry_buf = io.StringIO()
        dry_res = cleanup.run_cleanup(storage=storage, dry_run=True, now=now, log_stream=dry_buf)
        self.assertTrue(dry_res["ok"])
        self.assertEqual(dry_res["work_deleted"], 1)
        self.assertEqual(dry_res["videos_deleted"], 1)
        self.assertEqual(dry_res["thumbs_deleted"], 1)
        self.assertEqual(storage.deletes, [])
        self.assertEqual(storage.run_patches, [])

        # Real run: expired deleted, fresh untouched.
        live_buf = io.StringIO()
        res = cleanup.run_cleanup(storage=storage, dry_run=False, now=now, log_stream=live_buf)
        self.assertTrue(res["ok"])
        self.assertEqual(res["work_deleted"], 1)
        self.assertEqual(res["videos_deleted"], 1)
        self.assertEqual(res["thumbs_deleted"], 1)

        self.assertEqual(storage.runs["run-work-expired"]["work_path"], "")
        self.assertTrue(storage.runs["run-work-expired"]["video_path"])
        self.assertEqual(storage.runs["run-video-expired"]["video_path"], "")
        self.assertEqual(storage.runs["run-video-expired"]["thumbnail_path"], "")
        self.assertTrue(storage.runs["run-fresh"]["work_path"])
        self.assertTrue(storage.runs["run-fresh"]["video_path"])

        self.assertIn(("work", "uid-secret-alpha/run-work-expired/work.tar.gz"), storage.deletes)
        self.assertIn(("reels", "uid-secret-beta/run-video-expired/reel.mp4"), storage.deletes)
        self.assertIn(("reels", "uid-secret-beta/run-video-expired/thumb.jpg"), storage.deletes)
        self.assertIn(("work", "uid-secret-gamma/run-fresh/work.tar.gz"), storage.objects)

        log_text = dry_buf.getvalue() + live_buf.getvalue()
        self.assertIn("storage_alert level=warning", log_text)
        for forbidden in (
            "uid-secret-alpha",
            "uid-secret-beta",
            "uid-secret-gamma",
            "run-work-expired",
            "run-video-expired",
            "run-fresh",
            "work.tar.gz",
            "reel.mp4",
            "thumb.jpg",
        ):
            self.assertNotIn(forbidden, log_text)


class WorkflowValidationTests(unittest.TestCase):
    def _load_workflow(self, name: str) -> Dict[str, Any]:
        path = WORKFLOWS_DIR / name
        self.assertTrue(path.is_file(), f"Missing workflow: {path}")
        raw = path.read_text(encoding="utf-8")
        data = yaml.safe_load(raw)
        self.assertIsInstance(data, dict)
        return data

    def test_make_reel_workflow_security(self) -> None:
        raw = (WORKFLOWS_DIR / "make-reel.yml").read_text(encoding="utf-8")
        wf = self._load_workflow("make-reel.yml")
        triggers = wf.get("on") or wf.get(True)
        self.assertIsInstance(triggers, dict)
        self.assertEqual(set(triggers.keys()), {"workflow_dispatch"})
        self.assertNotIn("pull_request", triggers)
        self.assertNotIn("push", triggers)
        self.assertEqual(wf.get("permissions"), {"contents": "read"})
        self.assertIn("job_id", str(wf.get("concurrency", {}).get("group", "")))
        job = wf["jobs"]["run-worker"]
        self.assertEqual(job.get("timeout-minutes"), 60)

        # Never interpolate inputs directly into shell `run:` commands.
        for step in job["steps"]:
            run_cmd = str(step.get("run") or "")
            self.assertNotIn("${{", run_cmd)
        self.assertIn("JOB_ID: ${{ inputs.job_id }}", raw)

    def test_ci_workflow_has_no_secrets_and_both_jobs(self) -> None:
        raw = (WORKFLOWS_DIR / "ci.yml").read_text(encoding="utf-8")
        wf = self._load_workflow("ci.yml")
        triggers = wf.get("on") or wf.get(True)
        self.assertIn("push", triggers)
        self.assertEqual(wf.get("permissions"), {"contents": "read"})
        self.assertNotIn("secrets.", raw)
        self.assertIn("python-tests", wf["jobs"])
        self.assertIn("web-tests", wf["jobs"])

    def test_cleanup_workflow_schedule_and_permissions(self) -> None:
        wf = self._load_workflow("cleanup.yml")
        triggers = wf.get("on") or wf.get(True)
        self.assertIn("schedule", triggers)
        self.assertIn("workflow_dispatch", triggers)
        self.assertEqual(wf.get("permissions"), {"contents": "read"})
        self.assertEqual(triggers["schedule"][0]["cron"], "0 3 * * *")

    def test_requirements_worker_excludes_heavy_local_packages(self) -> None:
        content = (REPO_ROOT / "requirements-worker.txt").read_text(encoding="utf-8")
        lines = [
            line.strip().lower()
            for line in content.splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        joined = "\n".join(lines)
        for forbidden in (
            "streamlit",
            "sqlalchemy",
            "alembic",
            "pyngrok",
            "google-generativeai",
            "pyarrow",
        ):
            self.assertNotIn(forbidden, joined)
        for required in (
            "requests",
            "python-dotenv",
            "pyyaml",
            "cryptography",
            "openai-whisper",
            "imageio-ffmpeg",
            "edge-tts",
            "playwright>=1.40.0",
            "pillow",
        ):
            self.assertIn(required, joined)


class SecurityRegressionTests(unittest.TestCase):
    """PROMPT 6B reproduction tests for cross-user paths, owner mismatch, cleanup, and cancel races."""

    def _never_run_pipeline(self) -> Any:
        def _boom(*args: Any, **kwargs: Any) -> str:
            raise AssertionError("Pipeline must not run on rejected job")
        return types.SimpleNamespace(execute_run=_boom, resume_run=_boom)

    def test_worker_rejects_cross_user_paths_and_downloads_nothing(self) -> None:
        cases = [
            {"work_path": "user-alice/run-1/work.tar.gz"},
            {"mode": "video", "input_video_path": "user-alice/videos/secret.mp4"},
            {
                "character_snapshot": [
                    {
                        "id": "c1",
                        "name": "Stolen",
                        "description": "",
                        "images": [{"label": "Front", "storage_path": "user-alice/characters/c1/front.png"}],
                    }
                ]
            },
            {"work_path": "user-bob/../user-alice/work.tar.gz"},
        ]
        for extra in cases:
            with self.subTest(extra=extra):
                run_row: Dict[str, Any] = {
                    "id": "run-bob",
                    "user_id": "user-bob",
                    "mode": "topic",
                    "topic": "hi",
                    "platforms": ["instagram"],
                    "video_engine": "ai_code",
                    "status": "QUEUED",
                }
                run_row.update(extra)
                storage = FakeSupabaseStorage(
                    runs={"run-bob": run_row},
                    jobs={
                        "job-bob": {
                            "id": "job-bob",
                            "user_id": "user-bob",
                            "run_id": "run-bob",
                            "status": "queued",
                        }
                    },
                    objects={
                        ("work", "user-alice/run-1/work.tar.gz"): b"secret",
                        ("uploads", "user-alice/videos/secret.mp4"): b"secret",
                        ("uploads", "user-alice/characters/c1/front.png"): b"secret",
                    },
                )

                dl_calls: List[Tuple[str, str]] = []
                orig_dl = storage.download_object

                def _spy_dl(bucket: str, path: str, dest: Any) -> bool:
                    dl_calls.append((bucket, path))
                    return orig_dl(bucket, path, dest)

                storage.download_object = _spy_dl  # type: ignore[method-assign]

                log_buf = io.StringIO()
                with tempfile.TemporaryDirectory() as tmp:
                    rc = worker.run_worker(
                        "job-bob",
                        storage=storage,
                        pipeline_module=self._never_run_pipeline(),
                        temp_root=tmp,
                        heartbeat_interval_s=60.0,
                        log_stream=log_buf,
                    )

                self.assertEqual(rc, 1)
                self.assertEqual(dl_calls, [])
                self.assertEqual(storage.runs["run-bob"]["status"], "FAILED")
                self.assertNotIn("user-alice", log_buf.getvalue())

    def test_worker_rejects_mismatched_job_and_run_owner_without_downloading(self) -> None:
        storage = FakeSupabaseStorage(
            runs={
                "run-alice": {
                    "id": "run-alice",
                    "user_id": "user-alice",
                    "mode": "topic",
                    "topic": "hi",
                    "platforms": ["instagram"],
                    "video_engine": "ai_code",
                    "status": "QUEUED",
                }
            },
            jobs={
                "job-bob": {
                    "id": "job-bob",
                    "user_id": "user-bob",
                    "run_id": "run-alice",
                    "status": "queued",
                }
            },
        )
        dl_calls: List[Tuple[str, str]] = []
        storage.download_object = lambda b, p, d: dl_calls.append((b, p))  # type: ignore[method-assign]

        with tempfile.TemporaryDirectory() as tmp:
            rc = worker.run_worker(
                "job-bob",
                storage=storage,
                pipeline_module=self._never_run_pipeline(),
                temp_root=tmp,
                heartbeat_interval_s=60.0,
                log_stream=io.StringIO(),
            )

        self.assertEqual(rc, 1)
        self.assertEqual(dl_calls, [])
        self.assertEqual(storage.runs["run-alice"]["status"], "FAILED")
        self.assertIn("owner", storage.runs["run-alice"]["error_message"].lower())

    def test_cleanup_skips_cross_user_paths_counts_errors_and_never_logs_paths(self) -> None:
        now = datetime(2026, 12, 25, 12, 0, 0, tzinfo=timezone.utc)
        storage = FakeSupabaseStorage(
            objects={
                ("work", "user-alice/r1/work.tar.gz"): b"alice-work",
                ("reels", "user-alice/r1/reel.mp4"): b"alice-video",
                ("reels", "user-alice/r1/thumb.jpg"): b"alice-thumb",
            },
            runs={
                "run-bob-bad": {
                    "id": "run-bob-bad",
                    "user_id": "user-bob",
                    "work_path": "user-alice/r1/work.tar.gz",
                    "video_path": "user-alice/r1/reel.mp4",
                    "thumbnail_path": "user-alice/r1/thumb.jpg",
                    "work_expires_at": "2026-12-20T00:00:00+00:00",
                    "video_expires_at": "2026-12-20T00:00:00+00:00",
                }
            },
        )
        del_calls: List[Tuple[str, str]] = []
        orig_del = storage.delete_object

        def _spy_del(bucket: str, path: str) -> bool:
            del_calls.append((bucket, path))
            return orig_del(bucket, path)

        storage.delete_object = _spy_del  # type: ignore[method-assign]

        log_buf = io.StringIO()
        res = cleanup.run_cleanup(storage=storage, dry_run=False, now=now, log_stream=log_buf)

        self.assertFalse(res["ok"])
        self.assertEqual(del_calls, [])
        self.assertGreaterEqual(res["errors"], 3)
        self.assertIn(("work", "user-alice/r1/work.tar.gz"), storage.objects)
        self.assertIn(("reels", "user-alice/r1/reel.mp4"), storage.objects)
        self.assertIn(("reels", "user-alice/r1/thumb.jpg"), storage.objects)
        logs = log_buf.getvalue()
        self.assertNotIn("user-alice", logs)
        self.assertNotIn("user-bob", logs)
        self.assertNotIn("run-bob-bad", logs)
        self.assertNotIn("reel.mp4", logs)

    def test_cancel_during_final_upload_keeps_cancelled_status(self) -> None:
        mp4_bytes = b"\x00\x00\x00\x18ftypmp42FAKE_VIDEO"
        storage = FakeSupabaseStorage(
            runs={
                "run-cancel-race": {
                    "id": "run-cancel-race",
                    "user_id": "user-alice",
                    "mode": "topic",
                    "topic": "race",
                    "platforms": ["instagram"],
                    "video_engine": "ai_code",
                    "status": "QUEUED",
                }
            },
            jobs={
                "job-cancel-race": {
                    "id": "job-cancel-race",
                    "user_id": "user-alice",
                    "run_id": "run-cancel-race",
                    "status": "queued",
                }
            },
        )

        orig_upload = storage.upload_object

        def _cancel_on_upload(bucket: str, path: str, src: Any, content_type: str, upsert: bool = True) -> str:
            res = orig_upload(bucket, path, src, content_type=content_type, upsert=upsert)
            # Simulate user cancelling right during the final MP4 upload.
            storage.runs["run-cancel-race"]["status"] = "CANCELLED"
            storage.jobs["job-cancel-race"]["status"] = "cancelled"
            return res

        storage.upload_object = _cancel_on_upload  # type: ignore[method-assign]

        def _patch_run_if_not(rid: str, excluded: Any, patch: Dict[str, Any]) -> Optional[Dict[str, Any]]:
            cur = str(storage.runs[rid].get("status") or "").upper()
            if cur in {s.upper() for s in excluded}:
                return None
            storage.runs[rid].update(patch)
            return dict(storage.runs[rid])

        def _update_job_if_not(jid: str, excluded: Any, patch: Dict[str, Any]) -> Optional[Dict[str, Any]]:
            cur = str(storage.jobs[jid].get("status") or "").lower()
            if cur in {s.lower() for s in excluded}:
                return None
            storage.jobs[jid].update(patch)
            return dict(storage.jobs[jid])

        storage.patch_run_if_not_status = _patch_run_if_not  # type: ignore[attr-defined]
        storage.update_job_if_not_status = _update_job_if_not  # type: ignore[attr-defined]

        def _fake_exec(rid: str, base_dir: Path, user_id: str) -> str:
            run_dir = Path(base_dir) / rid
            (run_dir / "sync_merge").mkdir(parents=True, exist_ok=True)
            (run_dir / "sync_merge" / "final.mp4").write_bytes(mp4_bytes)
            (run_dir / "sync_merge" / "output.json").write_text(
                json.dumps({"video_path": "sync_merge/final.mp4"}), encoding="utf-8"
            )
            (run_dir / "qc").mkdir(parents=True, exist_ok=True)
            (run_dir / "qc" / "report.json").write_text(json.dumps({"passed": True}), encoding="utf-8")
            (run_dir / "run.json").write_text(
                json.dumps({"run_id": rid, "user_id": user_id, "status": "PENDING_APPROVAL", "stages": {}}),
                encoding="utf-8",
            )
            return rid

        with tempfile.TemporaryDirectory() as tmp:
            rc = worker.run_worker(
                "job-cancel-race",
                storage=storage,
                pipeline_module=types.SimpleNamespace(execute_run=_fake_exec, resume_run=_fake_exec),
                temp_root=tmp,
                heartbeat_interval_s=60.0,
                log_stream=io.StringIO(),
            )

        self.assertEqual(rc, 0)
        self.assertEqual(storage.runs["run-cancel-race"]["status"], "CANCELLED")
        self.assertEqual(storage.jobs["job-cancel-race"]["status"], "cancelled")

    def test_worker_final_save_with_real_supabase_rest_storage_and_retries(self) -> None:
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading
        from urllib.parse import parse_qs, urlparse
        from core.storage.supabase_rest import SupabaseRESTStorage

        owner_id = "11111111-1111-4111-8111-111111111111"
        run_id = "run-http-save"
        job_id = "job-http-save"
        state: Dict[str, Any] = {
            "runs": {
                run_id: {
                    "id": run_id,
                    "user_id": owner_id,
                    "mode": "generate",
                    "topic": "Save test",
                    "status": "QUEUED",
                    "platforms": ["instagram"],
                    "video_engine": "placeholder",
                    "voice": "en-IN-PrabhatNeural",
                }
            },
            "jobs": {
                job_id: {
                    "id": job_id,
                    "user_id": owner_id,
                    "run_id": run_id,
                    "type": "generate",
                    "status": "running",
                }
            },
            "patch_calls": [],
            "fail_run_patch": False,
        }

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _send(self, code: int, body: Any) -> None:
                raw = json.dumps(body).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self) -> None:  # noqa: N802
                ln = int(self.headers.get("Content-Length") or 0)
                if ln:
                    self.rfile.read(ln)
                if self.path.startswith("/rest/v1/rpc/claim_job"):
                    return self._send(200, [state["jobs"][job_id]])
                if self.path.startswith("/storage/v1/object/"):
                    return self._send(200, {"Key": self.path})
                return self._send(200, [])

            def do_PUT(self) -> None:  # noqa: N802
                ln = int(self.headers.get("Content-Length") or 0)
                if ln:
                    self.rfile.read(ln)
                return self._send(200, {"Key": self.path})

            def do_GET(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                if parsed.path == "/rest/v1/runs":
                    return self._send(200, [state["runs"][run_id]])
                if parsed.path == "/rest/v1/jobs":
                    return self._send(200, [state["jobs"][job_id]])
                if parsed.path.startswith("/rest/v1/"):
                    return self._send(200, [])
                return self._send(404, {"error": "not found"})

            def do_PATCH(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                qs = parse_qs(parsed.query)
                ln = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(ln).decode("utf-8")) if ln else {}
                state["patch_calls"].append((parsed.path, qs, body))
                if parsed.path == "/rest/v1/runs":
                    if state["fail_run_patch"]:
                        return self._send(500, {"error": "db down"})
                    not_in = (qs.get("status") or [""])[0]
                    cur = str(state["runs"][run_id]["status"])
                    if not_in.startswith("not.in.(") and cur in not_in[8:-1].split(","):
                        return self._send(200, [])
                    state["runs"][run_id].update(body)
                    return self._send(200, [state["runs"][run_id]])
                if parsed.path == "/rest/v1/jobs":
                    not_in = (qs.get("status") or [""])[0]
                    cur = str(state["jobs"][job_id]["status"])
                    if not_in.startswith("not.in.(") and cur in not_in[8:-1].split(","):
                        return self._send(200, [])
                    state["jobs"][job_id].update(body)
                    return self._send(200, [state["jobs"][job_id]])
                return self._send(200, [])

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            storage = SupabaseRESTStorage(f"http://127.0.0.1:{port}", "fake-service-key")
            mp4_bytes = b"\x00\x00\x00\x18ftypmp42" + b"0" * 64

            def _fake_exec(rid: str, base_dir: Path, user_id: str) -> str:
                run_dir = Path(base_dir) / rid
                (run_dir / "sync_merge").mkdir(parents=True, exist_ok=True)
                (run_dir / "sync_merge" / "final.mp4").write_bytes(mp4_bytes)
                (run_dir / "sync_merge" / "output.json").write_text(
                    json.dumps({"video_path": "sync_merge/final.mp4"}), encoding="utf-8"
                )
                (run_dir / "qc").mkdir(parents=True, exist_ok=True)
                (run_dir / "qc" / "report.json").write_text(json.dumps({"passed": True}), encoding="utf-8")
                (run_dir / "run.json").write_text(
                    json.dumps({"run_id": rid, "user_id": user_id, "status": "PENDING_APPROVAL", "stages": {}}),
                    encoding="utf-8",
                )
                return rid

            buf = io.StringIO()
            with tempfile.TemporaryDirectory() as tmp:
                rc = worker.run_worker(
                    job_id,
                    storage=storage,
                    pipeline_module=types.SimpleNamespace(execute_run=_fake_exec, resume_run=_fake_exec),
                    temp_root=tmp,
                    heartbeat_interval_s=60.0,
                    log_stream=buf,
                )
            self.assertEqual(rc, 0, buf.getvalue())
            self.assertEqual(state["runs"][run_id]["status"], "PENDING_APPROVAL")
            self.assertEqual(state["jobs"][job_id]["status"], "succeeded")
            self.assertIn("ok", buf.getvalue())

            # Now simulate persistent 500 on final run save -> retries 3 times, logs failed, exits 1 (never cancelled)
            state["patch_calls"].clear()
            state["fail_run_patch"] = True
            state["runs"][run_id]["status"] = "QUEUED"
            state["jobs"][job_id]["status"] = "running"
            buf2 = io.StringIO()
            with tempfile.TemporaryDirectory() as tmp:
                rc2 = worker.run_worker(
                    job_id,
                    storage=storage,
                    pipeline_module=types.SimpleNamespace(execute_run=_fake_exec, resume_run=_fake_exec),
                    temp_root=tmp,
                    heartbeat_interval_s=60.0,
                    log_stream=buf2,
                )
            self.assertEqual(rc2, 1, buf2.getvalue())
            self.assertIn("failed", buf2.getvalue())
            self.assertNotIn("cancelled", buf2.getvalue())
            run_patches = [c for c in state["patch_calls"] if c[0] == "/rest/v1/runs"]
            self.assertGreaterEqual(len(run_patches), 6)  # 3 retries on PENDING_APPROVAL + 3 retries on FAILED
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
