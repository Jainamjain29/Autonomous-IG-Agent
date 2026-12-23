"""Tests for the multi-agent pipeline orchestrator (A2 & A4 guarantees)."""
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

repo_root = str(Path(__file__).resolve().parents[2])
if repo_root not in sys.path:
    sys.path.insert(0, repo_root)

from core.agent import BaseAgent
from core.contracts import AgentResult, AgentTask, RunSpec
from core.env import PROJECT_ROOT
from core.pipeline import (
    approve,
    execute_run,
    get_status,
    main as pipeline_main,
    publish,
    reject,
    resolve_publish_uncertain,
    resume_run,
    run_pipeline,
)
from core.registry import clear_registry, register_agent
from core.runfolder import (
    RunLock,
    RunLockError,
    create_run,
    get_default_runs_dir,
    list_runs,
    load_run,
    save_run,
)


class FakeContentAgent(BaseAgent):
    def __init__(self, counter=None):
        super().__init__(name="content")
        self.counter = counter

    def run(self, task: AgentTask) -> AgentResult:
        if self.counter is not None:
            self.counter.append("content")
        plan_path = self.write_output_json(
            task,
            "plan.json",
            {
                "title": "Test Title",
                "topic": task.spec.topic or "Test Topic",
                "script": "Narration text",
                "scenes": [{"id": 1, "narration": "Narration", "visual_prompt": "Prompt"}],
            },
        )
        return AgentResult(status="ok", outputs={"plan": str(plan_path)}, summary="Plan generated")


class FakeVideoGenAgent(BaseAgent):
    def __init__(self, fail_once=False, counter=None):
        super().__init__(name="video_gen")
        self.fail_once = fail_once
        self.failed = False
        self.counter = counter

    def run(self, task: AgentTask) -> AgentResult:
        if self.counter is not None:
            self.counter.append("video_gen")
        if self.fail_once and not self.failed:
            self.failed = True
            return AgentResult(status="failed", error="transient video error")
        clips_path = self.write_output_json(
            task,
            "clips.json",
            {"clips": [{"scene_id": 1, "path": "scene_1.mp4", "duration_s": 5.0}]},
        )
        return AgentResult(status="ok", outputs={"clips": str(clips_path)}, summary="Clips generated")


class FakeSyncMergeAgent(BaseAgent):
    def __init__(self, counter=None):
        super().__init__(name="sync_merge")
        self.counter = counter

    def run(self, task: AgentTask) -> AgentResult:
        if self.counter is not None:
            self.counter.append("sync_merge")
        video_file = Path(task.run_dir) / "sync_merge" / "final_video.mp4"
        video_file.parent.mkdir(parents=True, exist_ok=True)
        video_file.write_bytes(b"fake-video-bytes-v1")
        out_path = self.write_output_json(
            task,
            "output.json",
            {
                "video_path": "sync_merge/final_video.mp4",
                "audio_path": "sync_merge/audio.mp3",
                "duration_s": 5.0,
            },
        )
        return AgentResult(status="ok", outputs={"video": str(out_path)}, summary="Video synced and merged")


class FakeQCAgent(BaseAgent):
    def __init__(self, should_pass: bool = True, counter=None):
        super().__init__(name="qc")
        self.should_pass = should_pass
        self.counter = counter

    def run(self, task: AgentTask) -> AgentResult:
        if self.counter is not None:
            self.counter.append("qc")
        report_path = self.write_output_json(
            task,
            "report.json",
            {
                "passed": self.should_pass,
                "checks": [{"name": "aspect_ratio", "passed": self.should_pass, "severity": "blocker"}],
                "ai_review": {
                    "enabled": False,
                    "model": "",
                    "suggestions": [{"area": "pacing", "suggestion": "Looks good"}],
                    "error": None,
                },
            },
        )
        status = "ok" if self.should_pass else "failed"
        return AgentResult(
            status=status,
            outputs={"report": str(report_path)},
            summary="QC passed" if self.should_pass else "QC failed",
        )


class FakePostingAgent(BaseAgent):
    def __init__(self, post_status: str = "published", dry_run_status: str = "dry_run"):
        super().__init__(name="posting")
        self.post_status = post_status
        self.dry_run_status = dry_run_status
        self.calls = []

    def run(self, task: AgentTask) -> AgentResult:
        is_dry = bool(task.spec.extra.get("dry_run", False))
        self.calls.append({"dry_run": is_dry})
        st = self.dry_run_status if is_dry else self.post_status
        res_path = self.write_output_json(
            task,
            "result.json",
            {
                "posts": [
                    {
                        "platform": "instagram",
                        "status": st,
                        "platform_post_id": None if is_dry or st == "skipped" else "17841440000",
                        "permalink": "https://instagram.com/reel/xyz" if st in ("published", "ok") else None,
                    }
                ]
            },
        )
        return AgentResult(status="ok", outputs={"result": str(res_path)}, summary=f"status={st}")


class TestPipelineOrchestrator(unittest.TestCase):
    def setUp(self):
        clear_registry()
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.base_dir = Path(self.tmp_dir.name)
        self.calls = []
        self.posting = FakePostingAgent()

        register_agent("content", FakeContentAgent(self.calls))
        register_agent("video_gen", FakeVideoGenAgent(counter=self.calls))
        register_agent("sync_merge", FakeSyncMergeAgent(self.calls))
        register_agent("qc", FakeQCAgent(should_pass=True, counter=self.calls))
        register_agent("posting", self.posting)

    def tearDown(self):
        self.tmp_dir.cleanup()
        clear_registry()

    def test_pipeline_normal_run_halts_at_pending_approval(self):
        spec = RunSpec(mode="generate", topic="Autonomous AI")
        run_id = run_pipeline(spec, base_dir=self.base_dir)

        status_data = get_status(run_id, base_dir=self.base_dir)
        self.assertEqual(status_data["status"], "PENDING_APPROVAL")
        self.assertEqual(status_data["stages"]["content"]["status"], "ok")
        self.assertEqual(status_data["stages"]["video_gen"]["status"], "ok")
        self.assertEqual(status_data["stages"]["sync_merge"]["status"], "ok")
        self.assertEqual(status_data["stages"]["qc"]["status"], "ok")
        self.assertEqual(status_data["stages"]["posting"]["status"], "pending")
        self.assertIsNone(status_data["worker_pid"])

    def test_create_and_execute_are_separate(self):
        spec = RunSpec(mode="generate", topic="Split Run", video_engine="placeholder")
        run_id = create_run(spec, base_dir=self.base_dir)
        self.assertEqual(get_status(run_id, base_dir=self.base_dir)["status"], "CREATED")
        execute_run(run_id, base_dir=self.base_dir)
        self.assertEqual(get_status(run_id, base_dir=self.base_dir)["status"], "PENDING_APPROVAL")

    def test_resume_reuses_completed_stages(self):
        vg = FakeVideoGenAgent(fail_once=True, counter=self.calls)
        register_agent("video_gen", vg)
        spec = RunSpec(mode="generate", topic="Resume Test")
        run_id = run_pipeline(spec, base_dir=self.base_dir)
        self.assertEqual(get_status(run_id, base_dir=self.base_dir)["status"], "FAILED")
        self.assertEqual(self.calls, ["content", "video_gen"])

        self.calls.clear()
        resume_run(run_id, base_dir=self.base_dir)
        self.assertEqual(get_status(run_id, base_dir=self.base_dir)["status"], "PENDING_APPROVAL")
        self.assertEqual(self.calls, ["video_gen", "sync_merge", "qc"])

    def test_publish_refused_without_approval(self):
        spec = RunSpec(mode="generate", topic="Test Refusal")
        run_id = run_pipeline(spec, base_dir=self.base_dir)

        with self.assertRaises(RuntimeError) as ctx:
            publish(run_id, base_dir=self.base_dir)
        self.assertIn("approval.json not found", str(ctx.exception))

    def test_approve_stores_hashes_and_dry_run_returns_approved(self):
        spec = RunSpec(mode="generate", topic="Approval Gate")
        run_id = run_pipeline(spec, base_dir=self.base_dir)

        approval = approve(run_id, reviewer="alice", notes="Looks great", base_dir=self.base_dir)
        self.assertTrue(approval["approved"])
        self.assertTrue(approval["plan_sha256"])
        self.assertTrue(approval["video_sha256"])

        res_dry = publish(run_id, dry_run=True, base_dir=self.base_dir)
        self.assertEqual(res_dry.status, "ok")
        self.assertEqual(get_status(run_id, base_dir=self.base_dir)["status"], "APPROVED")

        events = (self.base_dir / run_id / "events.jsonl").read_text(encoding="utf-8")
        self.assertIn('"dry_run"', events)

        res = publish(run_id, base_dir=self.base_dir)
        self.assertEqual(res.status, "ok")
        self.assertEqual(get_status(run_id, base_dir=self.base_dir)["status"], "COMPLETED")

    def test_all_skipped_returns_approved(self):
        register_agent("posting", FakePostingAgent(post_status="skipped"))
        run_id = run_pipeline(RunSpec(mode="generate", topic="Skip All"), base_dir=self.base_dir)
        approve(run_id, base_dir=self.base_dir)

        res = publish(run_id, base_dir=self.base_dir)
        self.assertEqual(res.status, "skipped")
        status_data = get_status(run_id, base_dir=self.base_dir)
        self.assertEqual(status_data["status"], "APPROVED")
        self.assertIn("skipped", status_data["error"].lower())

    def test_reject_prevents_publish(self):
        run_id = run_pipeline(RunSpec(mode="generate", topic="Reject Me"), base_dir=self.base_dir)
        with self.assertRaises(ValueError):
            reject(run_id, reason="   ", base_dir=self.base_dir)
        reject(run_id, reason="bad hook", base_dir=self.base_dir)
        self.assertEqual(get_status(run_id, base_dir=self.base_dir)["status"], "REJECTED")

        with self.assertRaises(RuntimeError) as ctx:
            publish(run_id, base_dir=self.base_dir)
        self.assertIn("REJECTED", str(ctx.exception))

    def test_publish_refuses_if_plan_or_video_changed_after_approval(self):
        run_id = run_pipeline(RunSpec(mode="generate", topic="Tamper"), base_dir=self.base_dir)
        approve(run_id, base_dir=self.base_dir)

        plan_file = self.base_dir / run_id / "content" / "plan.json"
        plan_file.write_text('{"tampered": true}', encoding="utf-8")
        with self.assertRaises(RuntimeError) as ctx:
            publish(run_id, base_dir=self.base_dir)
        self.assertIn("plan.json changed", str(ctx.exception))

        # Restore plan and tamper video
        run_id2 = run_pipeline(RunSpec(mode="generate", topic="Tamper2"), base_dir=self.base_dir)
        approve(run_id2, base_dir=self.base_dir)
        (self.base_dir / run_id2 / "sync_merge" / "final_video.mp4").write_bytes(b"tampered")
        with self.assertRaises(RuntimeError) as ctx2:
            publish(run_id2, base_dir=self.base_dir)
        self.assertIn("final video changed", str(ctx2.exception))

    def test_publish_refuses_completed_and_stuck_publishing(self):
        run_id = run_pipeline(RunSpec(mode="generate", topic="Guards"), base_dir=self.base_dir)
        approve(run_id, base_dir=self.base_dir)

        # Simulate crash stuck in PUBLISHING
        meta = load_run(run_id, base_dir=self.base_dir)
        meta["status"] = "PUBLISHING"
        save_run(self.base_dir / run_id, meta)

        with self.assertRaises(RuntimeError) as ctx:
            publish(run_id, base_dir=self.base_dir)
        self.assertIn("check instagram first", str(ctx.exception).lower())

        # Explicit confirmation allows retry and completes
        publish(run_id, confirm_retry_publishing=True, base_dir=self.base_dir)
        self.assertEqual(get_status(run_id, base_dir=self.base_dir)["status"], "COMPLETED")

        # Second publish refused
        with self.assertRaises(RuntimeError) as ctx2:
            publish(run_id, base_dir=self.base_dir)
        self.assertIn("COMPLETED", str(ctx2.exception))

    def test_dead_worker_pid_reports_interrupted(self):
        run_id = create_run(RunSpec(mode="generate", topic="Dead Worker"), base_dir=self.base_dir)
        meta = load_run(run_id, base_dir=self.base_dir)
        meta["status"] = "RUNNING"
        meta["worker_pid"] = 999999
        save_run(self.base_dir / run_id, meta)

        with mock.patch("core.runfolder.is_pid_alive", return_value=False):
            st = get_status(run_id, base_dir=self.base_dir)
            self.assertEqual(st["status"], "INTERRUPTED")
            listed = list_runs(base_dir=self.base_dir)
            self.assertEqual(listed[0]["status"], "INTERRUPTED")

    def test_video_mode_skips_video_gen_and_sync_merge(self):
        spec = RunSpec(mode="video", video_path="workspace/input_video.mp4")
        run_id = run_pipeline(spec, base_dir=self.base_dir)

        status_data = get_status(run_id, base_dir=self.base_dir)
        self.assertEqual(status_data["status"], "PENDING_APPROVAL")
        self.assertEqual(status_data["stages"]["content"]["status"], "ok")
        self.assertEqual(status_data["stages"]["video_gen"]["status"], "skipped")
        self.assertEqual(status_data["stages"]["sync_merge"]["status"], "skipped")
        self.assertEqual(status_data["stages"]["qc"]["status"], "ok")

    def test_run_lock_blocks_double_start_resume_and_publish_before_agent_runs(self):
        # 1. Holding RunLock blocks execute_run before any agent runs
        run_id = create_run(RunSpec(mode="generate", topic="Lock Execute"), base_dir=self.base_dir)
        run_dir = self.base_dir / run_id
        with RunLock(run_dir, operation="external"):
            with self.assertRaises(RunLockError):
                execute_run(run_id, base_dir=self.base_dir)
        self.assertEqual(self.calls, [])
        self.assertEqual(get_status(run_id, base_dir=self.base_dir)["status"], "CREATED")

        # 2. Concurrent thread calling execute_run refuses second caller before agent executes twice
        started = threading.Event()
        release = threading.Event()
        concurrent_calls = []

        class BlockingContentAgent(FakeContentAgent):
            def run(self, task: AgentTask) -> AgentResult:
                concurrent_calls.append("content")
                started.set()
                release.wait(timeout=5.0)
                return super().run(task)

        register_agent("content", BlockingContentAgent())
        errors = []

        def worker():
            try:
                execute_run(run_id, base_dir=self.base_dir)
            except Exception as exc:
                errors.append(exc)

        t1 = threading.Thread(target=worker)
        t1.start()
        self.assertTrue(started.wait(timeout=5.0))
        try:
            with self.assertRaises(RunLockError):
                execute_run(run_id, base_dir=self.base_dir)
        finally:
            release.set()
            t1.join(timeout=5.0)

        self.assertEqual(errors, [])
        self.assertEqual(concurrent_calls, ["content"])
        self.assertEqual(get_status(run_id, base_dir=self.base_dir)["status"], "PENDING_APPROVAL")
        self.assertFalse((run_dir / ".run.lock").exists())

        # 3. Holding RunLock blocks resume_run before any agent runs
        meta = load_run(run_id, base_dir=self.base_dir)
        meta["status"] = "FAILED"
        meta["stages"]["qc"]["status"] = "failed"
        save_run(run_dir, meta)
        self.calls.clear()
        register_agent("content", FakeContentAgent(self.calls))
        with RunLock(run_dir, operation="external"):
            with self.assertRaises(RunLockError):
                resume_run(run_id, base_dir=self.base_dir)
        self.assertEqual(self.calls, [])

        # 4. Holding RunLock blocks publish and dry_run publish before posting agent runs
        meta["status"] = "PENDING_APPROVAL"
        meta["stages"]["qc"]["status"] = "ok"
        save_run(run_dir, meta)
        approve(run_id, base_dir=self.base_dir)
        with RunLock(run_dir, operation="external"):
            with self.assertRaises(RunLockError):
                publish(run_id, base_dir=self.base_dir)
            with self.assertRaises(RunLockError):
                publish(run_id, dry_run=True, base_dir=self.base_dir)
        self.assertEqual(self.posting.calls, [])

    def test_execute_run_refuses_active_running_status(self):
        run_id = create_run(RunSpec(mode="generate", topic="Active Worker"), base_dir=self.base_dir)
        meta = load_run(run_id, base_dir=self.base_dir)
        meta["status"] = "RUNNING"
        meta["worker_pid"] = os.getpid()
        save_run(self.base_dir / run_id, meta)

        with self.assertRaises(RuntimeError) as ctx:
            execute_run(run_id, base_dir=self.base_dir)
        self.assertIn("RUNNING", str(ctx.exception))
        self.assertEqual(self.calls, [])

    def test_stale_dead_owner_lock_takeover_succeeds(self):
        run_id = create_run(RunSpec(mode="generate", topic="Stale Lock"), base_dir=self.base_dir)
        run_dir = self.base_dir / run_id
        lock_path = run_dir / ".run.lock"
        lock_path.write_text(
            json.dumps({"pid": 999999, "operation": "execute", "started_at": "2020-01-01T00:00:00+00:00"}),
            encoding="utf-8",
        )

        with mock.patch("core.runfolder.is_pid_alive", return_value=False):
            execute_run(run_id, base_dir=self.base_dir)

        self.assertEqual(get_status(run_id, base_dir=self.base_dir)["status"], "PENDING_APPROVAL")
        self.assertFalse(lock_path.exists())

        # Corrupt lock older than 2s can also be taken over cleanly
        lock_path.write_text("{truncated", encoding="utf-8")
        old_ts = time.time() - 5.0
        os.utime(lock_path, (old_ts, old_ts))
        with RunLock(run_dir, operation="takeover"):
            self.assertTrue(lock_path.exists())
        self.assertFalse(lock_path.exists())

        # Lock with missing/invalid PID can be taken over cleanly
        lock_path.write_text(json.dumps({"operation": "unknown"}), encoding="utf-8")
        with RunLock(run_dir, operation="takeover_missing_pid"):
            data = json.loads(lock_path.read_text(encoding="utf-8"))
            self.assertEqual(data["pid"], os.getpid())
        self.assertFalse(lock_path.exists())

    def test_unknown_publish_outcome_sets_publish_uncertain_and_blocks_all_actions(self):
        register_agent("posting", FakePostingAgent(post_status="unknown"))
        run_id = run_pipeline(RunSpec(mode="generate", topic="Uncertain Post"), base_dir=self.base_dir)
        approve(run_id, base_dir=self.base_dir)

        res = publish(run_id, base_dir=self.base_dir)
        self.assertEqual(res.status, "failed")
        self.assertIn("PUBLISH_UNCERTAIN", res.error)
        self.assertIn("Check Instagram first", res.error)

        st = get_status(run_id, base_dir=self.base_dir)
        self.assertEqual(st["status"], "PUBLISH_UNCERTAIN")
        self.assertEqual(st["stages"]["posting"]["status"], "unknown")
        self.assertIn("check instagram first", st["stages"]["posting"]["error"].lower())
        self.assertIsNone(st["worker_pid"])

        events = (self.base_dir / run_id / "events.jsonl").read_text(encoding="utf-8")
        self.assertIn('"publish_uncertain"', events)

        for action in (
            lambda: execute_run(run_id, base_dir=self.base_dir),
            lambda: resume_run(run_id, base_dir=self.base_dir),
            lambda: approve(run_id, base_dir=self.base_dir),
            lambda: publish(run_id, base_dir=self.base_dir),
            lambda: publish(run_id, dry_run=True, base_dir=self.base_dir),
            lambda: publish(run_id, confirm_retry_publishing=True, base_dir=self.base_dir),
        ):
            with self.assertRaises(RuntimeError) as ctx:
                action()
            self.assertIn("Check Instagram first", str(ctx.exception))

    def test_dry_run_refused_while_publishing(self):
        run_id = run_pipeline(RunSpec(mode="generate", topic="Dry Run Guard"), base_dir=self.base_dir)
        approve(run_id, base_dir=self.base_dir)
        meta = load_run(run_id, base_dir=self.base_dir)
        meta["status"] = "PUBLISHING"
        save_run(self.base_dir / run_id, meta)

        with self.assertRaises(RuntimeError) as ctx:
            publish(run_id, dry_run=True, base_dir=self.base_dir)
        self.assertIn("Check Instagram first", str(ctx.exception))
        self.assertEqual(self.posting.calls, [])

    def test_dead_publishing_not_converted_to_interrupted(self):
        run_id = run_pipeline(RunSpec(mode="generate", topic="Dead Publishing"), base_dir=self.base_dir)
        approve(run_id, base_dir=self.base_dir)
        meta = load_run(run_id, base_dir=self.base_dir)
        meta["status"] = "PUBLISHING"
        meta["worker_pid"] = 999999
        save_run(self.base_dir / run_id, meta)

        with mock.patch("core.runfolder.is_pid_alive", return_value=False):
            st = get_status(run_id, base_dir=self.base_dir)
            self.assertEqual(st["status"], "PUBLISHING")
            listed = list_runs(base_dir=self.base_dir)
            self.assertEqual(listed[0]["status"], "PUBLISHING")

    def test_resolve_publish_uncertain_both_paths_and_dead_publishing(self):
        # Path 1: is_published=True requires permalink -> COMPLETED
        register_agent("posting", FakePostingAgent(post_status="unknown"))
        run_id1 = run_pipeline(RunSpec(mode="generate", topic="Resolve Live"), base_dir=self.base_dir)
        approve(run_id1, base_dir=self.base_dir)
        publish(run_id1, base_dir=self.base_dir)

        with self.assertRaises(ValueError):
            resolve_publish_uncertain(run_id1, is_published=True, permalink="   ", base_dir=self.base_dir)

        resolved1 = resolve_publish_uncertain(
            run_id1,
            is_published=True,
            permalink="https://instagram.com/reel/confirmed123",
            reviewer="alice",
            base_dir=self.base_dir,
        )
        self.assertEqual(resolved1["status"], "COMPLETED")
        self.assertIsNone(resolved1["worker_pid"])
        self.assertNotIn("error", resolved1)
        self.assertEqual(resolved1["stages"]["posting"]["status"], "ok")

        res_json = json.loads((self.base_dir / run_id1 / "posting" / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(res_json["posts"][0]["status"], "published")
        self.assertEqual(res_json["posts"][0]["permalink"], "https://instagram.com/reel/confirmed123")
        events1 = (self.base_dir / run_id1 / "events.jsonl").read_text(encoding="utf-8")
        self.assertIn('"publish_uncertain_resolved_published"', events1)

        # Path 2: is_published=False requires confirmed_not_live=True -> APPROVED
        run_id2 = run_pipeline(RunSpec(mode="generate", topic="Resolve Not Live"), base_dir=self.base_dir)
        approve(run_id2, base_dir=self.base_dir)
        publish(run_id2, base_dir=self.base_dir)

        with self.assertRaises(ValueError):
            resolve_publish_uncertain(run_id2, is_published=False, base_dir=self.base_dir)

        # Seed a sibling 'published' entry to confirm it is preserved untouched
        res2_path = self.base_dir / run_id2 / "posting" / "result.json"
        res2_data = json.loads(res2_path.read_text(encoding="utf-8"))
        res2_data["posts"].append({
            "platform": "youtube",
            "status": "published",
            "platform_post_id": "yt_keep_1",
            "permalink": "https://youtube.com/shorts/keep1",
        })
        res2_path.write_text(json.dumps(res2_data, indent=2), encoding="utf-8")

        resolved2 = resolve_publish_uncertain(
            run_id2,
            is_published=False,
            confirmed_not_live=True,
            reviewer="bob",
            base_dir=self.base_dir,
        )
        self.assertEqual(resolved2["status"], "APPROVED")
        self.assertIsNone(resolved2["worker_pid"])
        self.assertEqual(resolved2["stages"]["posting"]["status"], "pending")

        after_not_live = json.loads(res2_path.read_text(encoding="utf-8"))
        by_plat = {p["platform"]: p for p in after_not_live["posts"]}
        self.assertEqual(by_plat["instagram"]["status"], "failed")
        self.assertIn("bob", by_plat["instagram"]["error"])
        self.assertIn("not live", by_plat["instagram"]["error"].lower())
        self.assertEqual(by_plat["instagram"]["resolved_by"], "bob")
        self.assertTrue(by_plat["instagram"]["resolved_at"])
        self.assertEqual(by_plat["youtube"]["status"], "published")
        self.assertEqual(by_plat["youtube"]["platform_post_id"], "yt_keep_1")
        events2 = (self.base_dir / run_id2 / "events.jsonl").read_text(encoding="utf-8")
        self.assertIn('"publish_uncertain_resolved_not_live"', events2)

        # Path 3: stuck PUBLISHING with dead PID can be resolved; live PID is refused
        run_id3 = run_pipeline(RunSpec(mode="generate", topic="Resolve Stuck Publishing"), base_dir=self.base_dir)
        approve(run_id3, base_dir=self.base_dir)
        meta3 = load_run(run_id3, base_dir=self.base_dir)
        meta3["status"] = "PUBLISHING"
        meta3["worker_pid"] = os.getpid()
        save_run(self.base_dir / run_id3, meta3)

        with self.assertRaises(RuntimeError):
            resolve_publish_uncertain(
                run_id3,
                is_published=False,
                confirmed_not_live=True,
                base_dir=self.base_dir,
            )

        meta3["worker_pid"] = 999999
        save_run(self.base_dir / run_id3, meta3)
        with mock.patch("core.pipeline.is_pid_alive", return_value=False):
            resolved3 = resolve_publish_uncertain(
                run_id3,
                is_published=True,
                permalink="https://instagram.com/reel/stuck999",
                base_dir=self.base_dir,
            )
        self.assertEqual(resolved3["status"], "COMPLETED")
        self.assertIsNone(resolved3["worker_pid"])
        res_json3 = json.loads((self.base_dir / run_id3 / "posting" / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(res_json3["posts"][0]["status"], "published")
        self.assertEqual(res_json3["posts"][0]["permalink"], "https://instagram.com/reel/stuck999")

    def test_get_default_runs_dir_and_cli_respect_env_and_cwd(self):
        with tempfile.TemporaryDirectory() as other_cwd, tempfile.TemporaryDirectory() as custom_runs:
            prev_cwd = os.getcwd()
            try:
                os.chdir(other_cwd)
                with mock.patch.dict(os.environ, {}, clear=False):
                    os.environ.pop("IG_AGENT_RUNS_DIR", None)
                    self.assertEqual(get_default_runs_dir(), PROJECT_ROOT / "runs")

                with mock.patch.dict(os.environ, {"IG_AGENT_RUNS_DIR": custom_runs}, clear=False):
                    self.assertEqual(get_default_runs_dir(), Path(custom_runs))
                    with mock.patch.object(
                        sys,
                        "argv",
                        ["core.pipeline", "new", "--topic", "CLI Env Dir", "--create-only"],
                    ):
                        rc = pipeline_main()
                    self.assertEqual(rc, 0)
                    listed = list_runs()
                    self.assertEqual(len(listed), 1)
                    self.assertTrue((Path(custom_runs) / listed[0]["run_id"] / "run.json").exists())
            finally:
                os.chdir(prev_cwd)


if __name__ == "__main__":
    unittest.main()
