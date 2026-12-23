"""Tests for the multi-agent pipeline orchestrator (A2 & A4 guarantees)."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

repo_root = str(Path(__file__).resolve().parents[2])
if repo_root not in sys.path:
    sys.path.insert(0, repo_root)

from core.agent import BaseAgent
from core.contracts import AgentResult, AgentTask, RunSpec
from core.pipeline import (
    approve,
    execute_run,
    get_status,
    publish,
    reject,
    resume_run,
    run_pipeline,
)
from core.registry import clear_registry, register_agent
from core.runfolder import create_run, list_runs, load_run, save_run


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


if __name__ == "__main__":
    unittest.main()
