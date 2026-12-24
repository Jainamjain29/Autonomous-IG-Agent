"""End-to-end integration tests running the real 5-agent pipeline offline.

Covers:
- D1: Full lifecycle through core.registry and core.pipeline:
      ContentAgent -> VideoGenAgent (placeholder) -> SyncMergeAgent (audible sine TTS + FakeTranscriber)
      -> QCAgent (real ffmpeg/ffprobe checks) -> PENDING_APPROVAL -> approve()
      -> publish(dry_run=True) -> APPROVED + dry_run event -> publish() -> COMPLETED
- D2:
  - Existing-video mode (mode="video") with a real tiny 9:16 audible faststart MP4
  - Resume after a failed stage (VideoGenAgent fails once, ContentAgent is NOT re-run on resume)
  - Reject blocks publishing
  - Mutating content/plan.json or sync_merge/final_video.mp4 after approval refuses publish (SHA-256 mismatch)
  - Second publish after COMPLETED is refused
"""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union
from unittest import mock
from unittest.mock import patch

import imageio_ffmpeg

from agents.content.agent import ContentAgent
from agents.posting.agent import PostingAgent
from agents.qc.agent import QCAgent
from agents.sync_merge.agent import SyncMergeAgent
from agents.sync_merge.subtitles import FakeTranscriber
from agents.sync_merge.tts import TTSProvider
from agents.video_gen.agent import VideoGenAgent
from agents.video_gen.providers.placeholder import PlaceholderProvider
from core import pipeline
from core.contracts import RunSpec
from core.platforms.base import PublishAdapter, PublishRecord
from core.registry import clear_registry, register_agent
from core.testing import FakeLLM


class AudibleFakeTTSProvider(TTSProvider):
    """Offline TTS provider generating an audible 440 Hz sine tone MP3 via FFmpeg.

    QC rightly blocks silent audio (mean_volume <= -60 dB), so integration tests
    must synthesize real audible audio instead of anullsrc.
    """

    DEFAULT_VOICE = "en-IN-PrabhatNeural"

    def __init__(
        self,
        fixed_duration_s: Optional[float] = None,
        words_per_second: float = 2.5,
        default_voice: Optional[str] = None,
    ):
        self.fixed_duration_s = fixed_duration_s
        self.words_per_second = words_per_second
        self.default_voice = default_voice or self.DEFAULT_VOICE
        self.call_history: List[Dict[str, Any]] = []

    def generate_voiceover(
        self,
        text: str,
        output_path: Union[str, Path],
        voice: Optional[str] = None,
        rate: Optional[str] = None,
    ) -> Path:
        out = Path(output_path).resolve()
        out.parent.mkdir(parents=True, exist_ok=True)
        selected_voice = voice or self.default_voice

        self.call_history.append({
            "text": text,
            "output_path": str(out),
            "voice": selected_voice,
            "rate": rate,
        })

        if self.fixed_duration_s is not None:
            dur = max(0.5, float(self.fixed_duration_s))
        else:
            word_count = max(1, len(text.strip().split()))
            dur = max(0.5, round(word_count / self.words_per_second, 2))

        ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
        cmd = [
            ffmpeg_exe,
            "-y",
            "-f", "lavfi",
            "-i", "sine=frequency=440:sample_rate=44100",
            "-af", "volume=0.3",
            "-t", f"{dur:.3f}",
            "-c:a", "libmp3lame",
            "-b:a", "192k",
            str(out),
        ]
        res = subprocess.run(cmd, capture_output=True, text=True)
        if res.returncode != 0:
            raise RuntimeError(f"AudibleFakeTTS FFmpeg generation failed: {res.stderr}")

        return out


class FakeInstagramAdapter(PublishAdapter):
    """In-memory fake Instagram adapter returning deterministic dry_run and published records."""

    def __init__(self):
        super().__init__(platform="instagram")
        self.calls: List[Dict[str, Any]] = []

    def publish(self, video_path: str, text: str, dry_run: bool = False) -> PublishRecord:
        self.calls.append({
            "video_path": video_path,
            "text": text,
            "dry_run": dry_run,
        })
        if dry_run:
            return PublishRecord(
                platform="instagram",
                status="dry_run",
                platform_post_id=None,
                permalink=f"dry_run: {text}",
                error=None,
            )
        if not Path(video_path).is_file():
            return PublishRecord(
                platform="instagram",
                status="failed",
                error=f"Video file missing: {video_path}",
            )
        return PublishRecord(
            platform="instagram",
            status="published",
            platform_post_id="ig_fake_12345",
            permalink="https://www.instagram.com/reel/FAKE12345/",
            error=None,
        )


def make_audible_vertical_mp4(
    path: Union[str, Path],
    w: int = 720,
    h: int = 1280,
    seconds: float = 4.0,
) -> Path:
    """Create a real 9:16 H.264/AAC faststart MP4 with an audible sine tone."""
    out_path = Path(path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    cmd = [
        ffmpeg_exe,
        "-y",
        "-f", "lavfi",
        "-i", f"color=c=navy:s={w}x{h}:d={seconds:.3f}",
        "-f", "lavfi",
        "-i", f"sine=frequency=440:sample_rate=48000:d={seconds:.3f}",
        "-af", "volume=0.3",
        "-c:v", "libx264",
        "-pix_fmt", "yuv420p",
        "-r", "30",
        "-c:a", "aac",
        "-b:a", "128k",
        "-shortest",
        "-movflags", "+faststart",
        str(out_path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"FFmpeg failed to create audible vertical MP4: {res.stderr}")
    return out_path


def _read_events(run_dir: Path) -> List[Dict[str, Any]]:
    events_path = run_dir / "events.jsonl"
    if not events_path.exists():
        return []
    records: List[Dict[str, Any]] = []
    for line in events_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            records.append(json.loads(line))
    return records


def _build_script_plan(scene1_text: str, scene2_text: str, dur1: float, dur2: float) -> Dict[str, Any]:
    """Build a QC-compliant content plan dictionary matching ContentAgent schema."""
    full_script = f"{scene1_text} {scene2_text}"
    base_caption = (
        "Compact magnetic charging makes everyday carry cleaner and faster.\n"
        "Here is how this pocket-sized charger streamlines your desk and travel kit."
    )
    hashtags = ["#TechExplained", "#Gadgets", "#StreamOvate", "#Shorts"]
    return {
        "title": "Compact Magnetic Charger Review",
        "topic": "Compact magnetic wireless charger",
        "hook": scene1_text,
        "script": full_script,
        "scenes": [
            {
                "id": 1,
                "narration": scene1_text,
                "visual_prompt": "Close-up of a sleek compact magnetic wireless charger on a clean desk.",
                "duration_hint_s": dur1,
            },
            {
                "id": 2,
                "narration": scene2_text,
                "visual_prompt": "Hands folding a slim wireless charger and slipping it into a jacket pocket.",
                "duration_hint_s": dur2,
            },
        ],
        "caption": base_caption,
        "hashtags": hashtags,
        "platform_text": {
            "instagram": {
                "caption": f"{base_caption}\n\n{' '.join(hashtags)}",
            },
            "youtube": {
                "title": "Compact Magnetic Charger in 16 Seconds",
                "description": f"{base_caption}\n\nSubscribe for more concise tech explainers.",
            },
        },
    }


def _build_video_mode_plan() -> Dict[str, Any]:
    """Build a QC-compliant content plan dictionary for existing-video mode."""
    base_caption = "Quick look at our vertical product demo clip ready for publishing."
    hashtags = ["#TechDemo", "#Reels", "#StreamOvate", "#Video"]
    return {
        "title": "Vertical Product Demo Clip",
        "topic": "Vertical product demo clip",
        "hook": "Watch this compact vertical demo in action.",
        "script": "",
        "scenes": [],
        "caption": base_caption,
        "hashtags": hashtags,
        "platform_text": {
            "instagram": {
                "caption": f"{base_caption}\n\n{' '.join(hashtags)}",
            },
            "youtube": {
                "title": "Vertical Product Demo Clip",
                "description": base_caption,
            },
        },
    }


class TestE2EPipeline(unittest.TestCase):
    """True end-to-end integration tests using all five real agents."""

    SCENE_1_FULL = (
        "Today we are looking at a compact wireless charger that powers your phone and earbuds in seconds flat."
    )
    SCENE_2_FULL = (
        "Its foldable magnetic hinge slips straight into any pocket making daily travel charging effortless reliable and totally clutterfree."
    )

    SCENE_1_SHORT = "Meet this compact magnetic charger for daily travel."
    SCENE_2_SHORT = "Fold it flat and slip it into any pocket."

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.runs_dir = self.tmp_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.core_db_path = self.tmp_dir / "core.db"
        self.lock_path = self.tmp_dir / "posting.lock"

        self._prev_core_db_env = os.environ.get("CORE_DB_PATH")
        os.environ["CORE_DB_PATH"] = str(self.core_db_path)

        clear_registry()
        FakeLLM.reset()
        self.fake_llm = FakeLLM.get_instance()
        self.fake_ig = FakeInstagramAdapter()
        self.transcriber = FakeTranscriber()

        def _fake_execute_provider_call(
            provider: str,
            model: str,
            agent: str,
            messages: List[Dict[str, str]],
            temperature: float = 0.7,
            timeout_s: float = 30.0,
            expect_json: bool = False,
            **kwargs: Any,
        ) -> Tuple[str, int, int]:
            return self.fake_llm.call(
                agent=agent,
                model=model,
                messages=messages,
                expect_json=expect_json,
            )

        self._llm_patch = patch(
            "core.llm.gateway.execute_provider_call",
            side_effect=_fake_execute_provider_call,
        )
        self._llm_patch.start()

    def tearDown(self) -> None:
        self._llm_patch.stop()
        clear_registry()
        if self._prev_core_db_env is None:
            os.environ.pop("CORE_DB_PATH", None)
        else:
            os.environ["CORE_DB_PATH"] = self._prev_core_db_env
        self._tmp.cleanup()

    def _register_real_agents(self, tts_fixed_duration_s: float = 2.0) -> Dict[str, Any]:
        content_agent = ContentAgent()
        video_gen_agent = VideoGenAgent()
        sync_merge_agent = SyncMergeAgent(
            tts_provider=AudibleFakeTTSProvider(fixed_duration_s=tts_fixed_duration_s),
            transcriber_provider=self.transcriber,
        )
        qc_agent = QCAgent()
        posting_agent = PostingAgent(
            adapters={"instagram": self.fake_ig},
            lock_path=self.lock_path,
        )
        register_agent("content", content_agent)
        register_agent("video_gen", video_gen_agent)
        register_agent("sync_merge", sync_merge_agent)
        register_agent("qc", qc_agent)
        register_agent("posting", posting_agent)
        return {
            "content": content_agent,
            "video_gen": video_gen_agent,
            "sync_merge": sync_merge_agent,
            "qc": qc_agent,
            "posting": posting_agent,
        }

    def test_full_lifecycle_dry_run_and_publish(self) -> None:
        """D1: run_pipeline -> PENDING_APPROVAL -> approve -> dry_run -> APPROVED -> publish -> COMPLETED."""
        self._register_real_agents(tts_fixed_duration_s=8.0)
        plan = _build_script_plan(self.SCENE_1_FULL, self.SCENE_2_FULL, dur1=8.0, dur2=8.0)
        self.fake_llm.set_response("content", plan)

        spec = RunSpec(
            mode="script",
            topic="Compact magnetic wireless charger",
            script=f"{self.SCENE_1_FULL} {self.SCENE_2_FULL}",
            video_engine="placeholder",
            platforms=["instagram"],
        )

        # 1. Run full pipeline through Content -> VideoGen -> SyncMerge -> QC
        run_id = pipeline.run_pipeline(spec, base_dir=self.runs_dir)
        run_dir = self.runs_dir / run_id
        status = pipeline.get_status(run_id, base_dir=self.runs_dir)

        self.assertEqual(status["status"], "PENDING_APPROVAL", msg=f"Run failed: {status.get('error')}")
        for stage in ("content", "video_gen", "sync_merge", "qc"):
            self.assertEqual(status["stages"][stage]["status"], "ok", msg=f"Stage {stage}: {status['stages'][stage]}")

        # Verify QC report genuinely passed all blockers
        qc_report = json.loads((run_dir / "qc" / "report.json").read_text(encoding="utf-8"))
        self.assertTrue(qc_report["passed"], msg=f"QC report failed: {qc_report}")
        failing_blockers = [
            c for c in qc_report["checks"] if c.get("severity") == "blocker" and not c.get("passed")
        ]
        self.assertEqual(failing_blockers, [])

        # Verify sync_merge produced >= 15s audible video and SRT
        sync_out = json.loads((run_dir / "sync_merge" / "output.json").read_text(encoding="utf-8"))
        self.assertGreaterEqual(sync_out["duration_s"], 15.0)
        self.assertTrue((run_dir / "sync_merge" / "final_video.mp4").is_file())
        self.assertTrue((run_dir / "sync_merge" / "subtitles.srt").is_file())

        # Verify core.db isolated inside temp dir
        self.assertTrue(self.core_db_path.is_file())

        # 2. Approve
        approval = pipeline.approve(run_id, reviewer="qa_engineer", notes="Looks good", base_dir=self.runs_dir)
        self.assertTrue(approval["approved"])
        self.assertIsNotNone(approval["plan_sha256"])
        self.assertIsNotNone(approval["video_sha256"])
        self.assertEqual(pipeline.get_status(run_id, base_dir=self.runs_dir)["status"], "APPROVED")

        # 3. Dry run publish -> remains APPROVED and logs dry_run event
        dry_res = pipeline.publish(run_id, dry_run=True, base_dir=self.runs_dir)
        self.assertEqual(dry_res.status, "ok", msg=f"Dry run failed: {dry_res.error}")
        self.assertEqual(pipeline.get_status(run_id, base_dir=self.runs_dir)["status"], "APPROVED")
        events = _read_events(run_dir)
        dry_run_events = [e for e in events if e.get("event") == "dry_run"]
        self.assertTrue(len(dry_run_events) >= 1, msg=f"Expected dry_run event in {events}")
        self.assertEqual(len(self.fake_ig.calls), 1)
        self.assertTrue(self.fake_ig.calls[0]["dry_run"])

        # 4. Real publish (via FakeInstagramAdapter) -> COMPLETED
        pub_res = pipeline.publish(run_id, dry_run=False, base_dir=self.runs_dir)
        self.assertEqual(pub_res.status, "ok", msg=f"Publish failed: {pub_res.error}")
        self.assertEqual(pipeline.get_status(run_id, base_dir=self.runs_dir)["status"], "COMPLETED")
        self.assertEqual(len(self.fake_ig.calls), 2)
        self.assertFalse(self.fake_ig.calls[1]["dry_run"])

        # Verify posting/result.json contains published status and permalink
        posting_result = json.loads((run_dir / "posting" / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(len(posting_result["posts"]), 1)
        ig_post = posting_result["posts"][0]
        self.assertEqual(ig_post["platform"], "instagram")
        self.assertEqual(ig_post["status"], "published")
        self.assertEqual(ig_post["platform_post_id"], "ig_fake_12345")
        self.assertEqual(ig_post["permalink"], "https://www.instagram.com/reel/FAKE12345/")

    def test_existing_video_mode_skips_gen_and_sync(self) -> None:
        """D2: Existing-video mode skips video_gen/sync_merge, runs Content+QC+Posting cleanly."""
        self._register_real_agents(tts_fixed_duration_s=2.0)
        self.fake_llm.set_response("content", _build_video_mode_plan())

        existing_mp4 = make_audible_vertical_mp4(
            self.tmp_dir / "existing_reel.mp4",
            w=720,
            h=1280,
            seconds=4.0,
        )
        spec = RunSpec(
            mode="video",
            topic="Vertical product demo clip",
            video_path=str(existing_mp4),
            platforms=["instagram"],
        )

        run_id = pipeline.run_pipeline(spec, base_dir=self.runs_dir)
        run_dir = self.runs_dir / run_id
        status = pipeline.get_status(run_id, base_dir=self.runs_dir)

        self.assertEqual(status["status"], "PENDING_APPROVAL", msg=f"Run failed: {status.get('error')}")
        self.assertEqual(status["stages"]["content"]["status"], "ok")
        self.assertEqual(status["stages"]["video_gen"]["status"], "skipped")
        self.assertEqual(status["stages"]["sync_merge"]["status"], "skipped")
        self.assertEqual(status["stages"]["qc"]["status"], "ok")

        qc_report = json.loads((run_dir / "qc" / "report.json").read_text(encoding="utf-8"))
        self.assertTrue(qc_report["passed"], msg=f"QC failed: {qc_report}")

        pipeline.approve(run_id, reviewer="qa", base_dir=self.runs_dir)
        pub_res = pipeline.publish(run_id, dry_run=False, base_dir=self.runs_dir)
        self.assertEqual(pub_res.status, "ok", msg=f"Publish failed: {pub_res.error}")
        self.assertEqual(pipeline.get_status(run_id, base_dir=self.runs_dir)["status"], "COMPLETED")

        posting_result = json.loads((run_dir / "posting" / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(posting_result["posts"][0]["status"], "published")
        self.assertEqual(posting_result["posts"][0]["permalink"], "https://www.instagram.com/reel/FAKE12345/")

    def test_resume_after_failed_video_gen_skips_content_rerun(self) -> None:
        """D2: VideoGenAgent fails first run -> FAILED (content=ok) -> resume_run skips ContentAgent."""
        agents = self._register_real_agents(tts_fixed_duration_s=2.0)
        plan = _build_script_plan(self.SCENE_1_SHORT, self.SCENE_2_SHORT, dur1=4.0, dur2=4.0)
        self.fake_llm.set_response("content", plan)

        spec = RunSpec(
            mode="script",
            topic="Compact magnetic wireless charger",
            script=f"{self.SCENE_1_SHORT} {self.SCENE_2_SHORT}",
            video_engine="placeholder",
            platforms=["instagram"],
        )

        orig_generate = PlaceholderProvider.generate
        fail_state = {"fail_first_run": True}

        def _flaky_generate(self_prov, scene, character, out_path, target=None):
            if fail_state["fail_first_run"]:
                raise RuntimeError("Simulated transient VideoGen failure")
            return orig_generate(self_prov, scene, character, out_path, target=target)

        with patch.object(agents["content"], "run", wraps=agents["content"].run) as content_spy, \
             patch.object(PlaceholderProvider, "generate", new=_flaky_generate):
            run_id = pipeline.run_pipeline(spec, base_dir=self.runs_dir)
            failed_status = pipeline.get_status(run_id, base_dir=self.runs_dir)

            self.assertEqual(failed_status["status"], "FAILED")
            self.assertEqual(failed_status["stages"]["content"]["status"], "ok")
            self.assertEqual(failed_status["stages"]["video_gen"]["status"], "failed")
            self.assertEqual(content_spy.call_count, 1)
            llm_calls_after_first = len(self.fake_llm.recorded_calls)

            # Second attempt succeeds
            fail_state["fail_first_run"] = False
            pipeline.resume_run(run_id, base_dir=self.runs_dir)
            resumed_status = pipeline.get_status(run_id, base_dir=self.runs_dir)

            self.assertEqual(
                resumed_status["status"],
                "PENDING_APPROVAL",
                msg=f"Resume failed: {resumed_status.get('error')}",
            )
            self.assertEqual(resumed_status["stages"]["content"]["status"], "ok")
            self.assertEqual(resumed_status["stages"]["video_gen"]["status"], "ok")
            self.assertEqual(resumed_status["stages"]["sync_merge"]["status"], "ok")
            self.assertEqual(resumed_status["stages"]["qc"]["status"], "ok")

            # ContentAgent MUST NOT have been re-executed
            self.assertEqual(content_spy.call_count, 1)
            self.assertEqual(len(self.fake_llm.recorded_calls), llm_calls_after_first)

    def test_reject_prevents_publishing(self) -> None:
        """D2: reject(run_id, reason=...) -> REJECTED -> publish() raises RuntimeError."""
        self._register_real_agents(tts_fixed_duration_s=2.0)
        plan = _build_script_plan(self.SCENE_1_SHORT, self.SCENE_2_SHORT, dur1=4.0, dur2=4.0)
        self.fake_llm.set_response("content", plan)

        spec = RunSpec(
            mode="script",
            topic="Compact magnetic wireless charger",
            script=f"{self.SCENE_1_SHORT} {self.SCENE_2_SHORT}",
            video_engine="placeholder",
            platforms=["instagram"],
        )

        run_id = pipeline.run_pipeline(spec, base_dir=self.runs_dir)
        self.assertEqual(pipeline.get_status(run_id, base_dir=self.runs_dir)["status"], "PENDING_APPROVAL")

        rejection = pipeline.reject(run_id, reason="needs better hook", reviewer="qa", base_dir=self.runs_dir)
        self.assertTrue(rejection["rejected"])
        self.assertEqual(rejection["reason"], "needs better hook")
        self.assertEqual(pipeline.get_status(run_id, base_dir=self.runs_dir)["status"], "REJECTED")

        with self.assertRaises(RuntimeError) as ctx:
            pipeline.publish(run_id, base_dir=self.runs_dir)
        self.assertIn("REJECTED", str(ctx.exception))
        self.assertEqual(self.fake_ig.calls, [])

    def test_file_changed_after_approval_refuses_publish(self) -> None:
        """D2: Mutating plan.json or final_video.mp4 after approval triggers SHA-256 refusal."""
        self._register_real_agents(tts_fixed_duration_s=2.0)
        plan = _build_script_plan(self.SCENE_1_SHORT, self.SCENE_2_SHORT, dur1=4.0, dur2=4.0)
        self.fake_llm.set_response("content", plan)

        spec = RunSpec(
            mode="script",
            topic="Compact magnetic wireless charger",
            script=f"{self.SCENE_1_SHORT} {self.SCENE_2_SHORT}",
            video_engine="placeholder",
            platforms=["instagram"],
        )

        run_id = pipeline.run_pipeline(spec, base_dir=self.runs_dir)
        run_dir = self.runs_dir / run_id
        self.assertEqual(pipeline.get_status(run_id, base_dir=self.runs_dir)["status"], "PENDING_APPROVAL")

        pipeline.approve(run_id, reviewer="qa", base_dir=self.runs_dir)

        plan_path = run_dir / "content" / "plan.json"
        video_path = run_dir / "sync_merge" / "final_video.mp4"
        orig_plan_bytes = plan_path.read_bytes()
        orig_video_bytes = video_path.read_bytes()

        with self.subTest(mutated="content/plan.json"):
            tampered_plan = json.loads(orig_plan_bytes.decode("utf-8"))
            tampered_plan["caption"] = tampered_plan["caption"] + " TAMPERED"
            plan_path.write_text(json.dumps(tampered_plan, indent=2), encoding="utf-8")

            with self.assertRaises(RuntimeError) as ctx:
                pipeline.publish(run_id, base_dir=self.runs_dir)
            err_lower = str(ctx.exception).lower()
            self.assertIn("changed since approval", err_lower)
            self.assertIn("sha256 mismatch", err_lower)
            plan_path.write_bytes(orig_plan_bytes)

        with self.subTest(mutated="sync_merge/final_video.mp4"):
            video_path.write_bytes(orig_video_bytes + b"\x00tamper")

            with self.assertRaises(RuntimeError) as ctx:
                pipeline.publish(run_id, base_dir=self.runs_dir)
            err_lower = str(ctx.exception).lower()
            self.assertIn("changed since approval", err_lower)
            self.assertIn("sha256 mismatch", err_lower)
            video_path.write_bytes(orig_video_bytes)

        self.assertEqual(self.fake_ig.calls, [])

    def test_second_publish_after_completed_refused(self) -> None:
        """D2: Calling publish() again after COMPLETED raises RuntimeError without double-posting."""
        self._register_real_agents(tts_fixed_duration_s=2.0)
        plan = _build_script_plan(self.SCENE_1_SHORT, self.SCENE_2_SHORT, dur1=4.0, dur2=4.0)
        self.fake_llm.set_response("content", plan)

        spec = RunSpec(
            mode="script",
            topic="Compact magnetic wireless charger",
            script=f"{self.SCENE_1_SHORT} {self.SCENE_2_SHORT}",
            video_engine="placeholder",
            platforms=["instagram"],
        )

        run_id = pipeline.run_pipeline(spec, base_dir=self.runs_dir)
        self.assertEqual(pipeline.get_status(run_id, base_dir=self.runs_dir)["status"], "PENDING_APPROVAL")

        pipeline.approve(run_id, reviewer="qa", base_dir=self.runs_dir)
        first_res = pipeline.publish(run_id, dry_run=False, base_dir=self.runs_dir)
        self.assertEqual(first_res.status, "ok", msg=f"First publish failed: {first_res.error}")
        self.assertEqual(pipeline.get_status(run_id, base_dir=self.runs_dir)["status"], "COMPLETED")
        self.assertEqual(len(self.fake_ig.calls), 1)

        with self.assertRaises(RuntimeError) as ctx:
            pipeline.publish(run_id, dry_run=False, base_dir=self.runs_dir)
        self.assertIn("COMPLETED", str(ctx.exception))
        self.assertEqual(len(self.fake_ig.calls), 1)


    def test_real_posting_uncertain_not_live_retry_completes_once(self) -> None:
        """A1: Real PostingAgent + InstagramAdapter + mocked HTTP: timeout -> PUBLISH_UNCERTAIN -> not live -> publish -> COMPLETED."""
        import requests
        from agents.posting.agent import PostingAgent
        from agents.posting.platforms.instagram import InstagramAdapter
        from core.registry import register_agent

        self._register_real_agents(tts_fixed_duration_s=2.0)
        plan = _build_script_plan(self.SCENE_1_SHORT, self.SCENE_2_SHORT, dur1=4.0, dur2=4.0)
        self.fake_llm.set_response("content", plan)

        # Register real PostingAgent using real InstagramAdapter (no fake adapter!)
        real_posting = PostingAgent(
            adapters={"instagram": InstagramAdapter()},
            lock_path=self.lock_path,
        )
        register_agent("posting", real_posting)

        spec = RunSpec(
            mode="script",
            topic="Compact magnetic wireless charger",
            script=f"{self.SCENE_1_SHORT} {self.SCENE_2_SHORT}",
            video_engine="placeholder",
            platforms=["instagram"],
        )
        run_id = pipeline.run_pipeline(spec, base_dir=self.runs_dir)
        self.assertEqual(pipeline.get_status(run_id, base_dir=self.runs_dir)["status"], "PENDING_APPROVAL")
        pipeline.approve(run_id, reviewer="jainam", base_dir=self.runs_dir)

        media_publish_calls = {"attempted": 0, "succeeded": 0}
        fake_settings = {
            "META_ACCESS_TOKEN": "IGAA_fake_token_for_test",
            "IG_USER_ID": "17841400000",
            "NGROK_AUTHTOKEN": "fake_ngrok_tok",
            "GRAPH_HOST": "graph.instagram.com",
            "GRAPH_VERSION": "v26.0",
        }

        def fake_requests_request(method, url, *args, **kwargs):
            resp = mock.MagicMock()
            resp.status_code = 200
            resp.ok = True
            url_s = str(url)
            if method.upper() == "POST":
                if "/media_publish" in url_s:
                    media_publish_calls["attempted"] += 1
                    if media_publish_calls["attempted"] == 1:
                        raise requests.ReadTimeout("timed out waiting for media_publish")
                    media_publish_calls["succeeded"] += 1
                    resp.json.return_value = {"id": "17909999"}
                    return resp
                # Container creation
                resp.json.return_value = {"id": f"container_{media_publish_calls['attempted'] + 1}"}
                return resp
            fields = str(kwargs.get("params", {}).get("fields", ""))
            if "status_code" in fields:
                resp.json.return_value = {"status_code": "FINISHED"}
            elif "permalink" in fields:
                resp.json.return_value = {"permalink": "https://www.instagram.com/reel/recovered/"}
            else:
                resp.json.return_value = {"id": "17841400000", "username": "streamovate"}
            return resp

        fake_httpd = mock.MagicMock()
        fake_httpd.server_address = ("127.0.0.1", 8999)

        fake_social = {
            "platform": "instagram",
            "account_id": fake_settings["IG_USER_ID"],
            "access_token": fake_settings["META_ACCESS_TOKEN"],
            "expires_at": None,
            "source": "db",
        }
        with mock.patch("database.get_setting", side_effect=lambda k: fake_settings.get(k)), \
             mock.patch("agents.posting.platforms.instagram.get_social_account", return_value=fake_social), \
             mock.patch("tunnel.start_file_server", return_value=fake_httpd), \
             mock.patch("tunnel.open_tunnel", return_value="https://fake.ngrok.io"), \
             mock.patch("tunnel.url_name", return_value="final_video.mp4"), \
             mock.patch("tunnel.check_public_url", return_value=None), \
             mock.patch("tunnel.stop", return_value=None), \
             mock.patch("ig_service.requests.request", side_effect=fake_requests_request), \
             mock.patch("ig_service.time.sleep", return_value=None):
            # 1. First publish hits ReadTimeout on media_publish -> PUBLISH_UNCERTAIN
            first_res = pipeline.publish(run_id, dry_run=False, base_dir=self.runs_dir)
            self.assertEqual(first_res.status, "failed")
            self.assertEqual(pipeline.get_status(run_id, base_dir=self.runs_dir)["status"], "PUBLISH_UNCERTAIN")
            result_file = self.runs_dir / run_id / "posting" / "result.json"
            res1 = json.loads(result_file.read_text(encoding="utf-8"))
            self.assertEqual(res1["posts"][0]["status"], "unknown")

            # 2. Confirm not live -> unknown flipped to failed with reviewer & timestamp note -> APPROVED
            pipeline.resolve_publish_uncertain(
                run_id,
                is_published=False,
                confirmed_not_live=True,
                reviewer="jainam",
                base_dir=self.runs_dir,
            )
            self.assertEqual(pipeline.get_status(run_id, base_dir=self.runs_dir)["status"], "APPROVED")
            res_after_resolve = json.loads(result_file.read_text(encoding="utf-8"))
            self.assertEqual(res_after_resolve["posts"][0]["status"], "failed")
            self.assertIn("jainam", res_after_resolve["posts"][0]["error"])
            self.assertTrue(res_after_resolve["posts"][0]["resolved_at"])

            # 3. Retry publish -> succeeds -> COMPLETED with exactly 1 successful media_publish
            second_res = pipeline.publish(run_id, dry_run=False, base_dir=self.runs_dir)
            self.assertEqual(second_res.status, "ok", msg=f"Retry failed: {second_res.error}")
            self.assertEqual(pipeline.get_status(run_id, base_dir=self.runs_dir)["status"], "COMPLETED")
            res2 = json.loads(result_file.read_text(encoding="utf-8"))
            self.assertEqual(res2["posts"][0]["status"], "published")
            self.assertEqual(res2["posts"][0]["platform_post_id"], "17909999")
            self.assertEqual(res2["posts"][0]["permalink"], "https://www.instagram.com/reel/recovered/")

        self.assertEqual(media_publish_calls["attempted"], 2)
        self.assertEqual(media_publish_calls["succeeded"], 1)


if __name__ == "__main__":
    unittest.main()
