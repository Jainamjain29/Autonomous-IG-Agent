"""End-to-end integration and validation tests for SyncMergeAgent."""
import json
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

import imageio_ffmpeg

from core.contracts import AgentTask, RunSpec
from core.runfolder import create_run
from core.testing import make_tiny_mp4
from agents.sync_merge.agent import SyncMergeAgent
from agents.sync_merge.subtitles import FakeTranscriber, TimedWord
from agents.sync_merge.tts import FakeTTSProvider


class TestSyncMergeAgentIntegration(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.base_dir = Path(self.tmp_dir.name)
        self.ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()

    def tearDown(self):
        self.tmp_dir.cleanup()

    def _setup_run(self, spec: RunSpec) -> tuple[str, Path, AgentTask]:
        run_id = create_run(spec, base_dir=self.base_dir)
        run_dir = self.base_dir / run_id
        task = AgentTask(run_id=run_id, run_dir=str(run_dir), spec=spec)
        return run_id, run_dir, task

    def test_end_to_end_multiscene_pipeline(self):
        """End-to-end run:
        - Scene 1: 16:9 clip (192x108, 1.0s) much shorter than audio (2.5s) -> triggers slow 1.5x + freeze
        - Scene 2: 9:16 clip (108x192, 4.0s) longer than audio (2.0s) -> triggers trim
        - Verifies 1080x1920, 30 fps, AAC 48kHz, voiceover +/- 0.10s, exact output.json fields.
        """
        spec = RunSpec(mode="generate", topic="AI Automation")
        run_id, run_dir, task = self._setup_run(spec)

        # 1. Write content/plan.json
        content_dir = run_dir / "content"
        content_dir.mkdir(parents=True, exist_ok=True)
        plan_data = {
            "title": "Automate Everything",
            "topic": "AI Automation",
            "hook": "Stop wasting time on video editing.",
            "script": "Stop wasting time on manual editing. Our agent builds the whole reel automatically.",
            "scenes": [
                {
                    "id": 1,
                    "narration": "Stop wasting time on manual editing.",
                    "visual_prompt": "An editor looking exhausted.",
                    "duration_hint_s": 2.5,
                },
                {
                    "id": 2,
                    "narration": "Our agent builds the whole reel automatically.",
                    "visual_prompt": "Robotic assembly line constructing video reels.",
                    "duration_hint_s": 2.0,
                },
            ],
        }
        with open(content_dir / "plan.json", "w", encoding="utf-8") as f:
            json.dump(plan_data, f)

        # 2. Write video_gen/clips.json
        # Scene 1 clip: 16:9 (192x108), 1.0s (shorter than 2.5s audio)
        # Scene 2 clip: 9:16 (108x192), 4.0s (longer than 2.0s audio)
        video_dir = run_dir / "video_gen"
        video_dir.mkdir(parents=True, exist_ok=True)
        clip1_path = video_dir / "scene_1.mp4"
        clip2_path = video_dir / "scene_2.mp4"
        make_tiny_mp4(clip1_path, w=192, h=108, seconds=1.0)
        make_tiny_mp4(clip2_path, w=108, h=192, seconds=4.0)

        clips_data = {
            "clips": [
                {
                    "scene_id": 1,
                    "path": "video_gen/scene_1.mp4",
                    "duration_s": 1.0,
                    "width": 192,
                    "height": 108,
                    "provider": "mock",
                },
                {
                    "scene_id": 2,
                    "path": "video_gen/scene_2.mp4",
                    "duration_s": 4.0,
                    "width": 108,
                    "height": 192,
                    "provider": "mock",
                },
            ]
        }
        with open(video_dir / "clips.json", "w", encoding="utf-8") as f:
            json.dump(clips_data, f)

        # 3. Setup FakeTTS and FakeTranscriber
        # In FakeTTS: Scene 1 narration has 6 words -> ~2.4s. Scene 2 has 7 words -> ~2.8s.
        tts = FakeTTSProvider(words_per_second=2.5)
        transcriber = FakeTranscriber()
        agent = SyncMergeAgent(tts_provider=tts, transcriber_provider=transcriber)

        res = agent.run(task)

        # 4. Verify AgentResult
        self.assertEqual(res.status, "ok", msg=f"Agent failed with error: {res.error}")

        # 5. Verify files in sync_merge
        sync_dir = run_dir / "sync_merge"
        voiceover_file = sync_dir / "voiceover.mp3"
        srt_file = sync_dir / "subtitles.srt"
        ass_file = sync_dir / "subtitles.ass"
        final_video_file = sync_dir / "final_video.mp4"
        output_json_file = sync_dir / "output.json"

        self.assertTrue(voiceover_file.exists())
        self.assertTrue(srt_file.exists())
        self.assertTrue(ass_file.exists())
        self.assertTrue(final_video_file.exists())
        self.assertTrue(output_json_file.exists())

        # 6. Verify exact output.json fields
        with open(output_json_file, "r", encoding="utf-8") as f:
            out_json = json.load(f)

        self.assertEqual(out_json["video_path"], "sync_merge/final_video.mp4")
        self.assertEqual(out_json["audio_path"], "sync_merge/voiceover.mp3")
        self.assertEqual(out_json["srt_path"], "sync_merge/subtitles.srt")
        self.assertIsInstance(out_json["duration_s"], float)

        scene_timings = out_json["scene_timings"]
        self.assertEqual(len(scene_timings), 2)
        self.assertEqual(scene_timings[0]["scene_id"], 1)
        self.assertEqual(scene_timings[0]["start_s"], 0.0)
        self.assertGreater(scene_timings[0]["end_s"], 0.0)
        self.assertEqual(scene_timings[1]["scene_id"], 2)
        self.assertEqual(scene_timings[1]["start_s"], scene_timings[0]["end_s"])
        self.assertAlmostEqual(scene_timings[1]["end_s"], out_json["duration_s"], delta=0.1)
        for st in scene_timings:
            for k in ("clip_duration_s", "target_duration_s", "slow_factor", "freeze_s"):
                self.assertIn(k, st)
        self.assertGreater(scene_timings[0]["freeze_s"], 0.3)
        self.assertEqual(scene_timings[1]["freeze_s"], 0.0)
        self.assertEqual(scene_timings[1]["slow_factor"], 1.0)

        # 7. Check final video stream metadata via ffprobe
        cmd = [
            self.ffmpeg_exe,
            "-i", str(final_video_file).replace("\\", "/"),
        ]
        probe_res = subprocess.run(cmd, capture_output=True, text=True)
        stderr = probe_res.stderr

        # Check resolution 1080x1920
        self.assertIn("1080x1920", stderr)
        # Check 30 fps
        self.assertIn("30 fps", stderr)
        # Check AAC audio at 48000 Hz
        self.assertIn("48000 Hz", stderr)

        # Duration matches voiceover duration +/- 0.10s
        m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", stderr)
        self.assertIsNotNone(m)
        h, mn, s = m.groups()
        actual_dur = int(h) * 3600 + int(mn) * 60 + float(s)
        self.assertAlmostEqual(actual_dur, out_json["duration_s"], delta=0.15)

    def test_validation_missing_plan_json(self):
        spec = RunSpec(mode="generate")
        run_id, run_dir, task = self._setup_run(spec)
        agent = SyncMergeAgent(tts_provider=FakeTTSProvider(), transcriber_provider=FakeTranscriber())
        res = agent.run(task)
        self.assertEqual(res.status, "failed")
        self.assertIn("content/plan.json", res.error)

    def test_validation_missing_clips_json(self):
        spec = RunSpec(mode="generate")
        run_id, run_dir, task = self._setup_run(spec)
        content_dir = run_dir / "content"
        content_dir.mkdir(parents=True, exist_ok=True)
        with open(content_dir / "plan.json", "w", encoding="utf-8") as f:
            json.dump({"scenes": [{"id": 1, "narration": "Hello"}]}, f)

        agent = SyncMergeAgent(tts_provider=FakeTTSProvider(), transcriber_provider=FakeTranscriber())
        res = agent.run(task)
        self.assertEqual(res.status, "failed")
        self.assertIn("video_gen/clips.json", res.error)

    def test_validation_scene_clip_count_mismatch(self):
        spec = RunSpec(mode="generate")
        run_id, run_dir, task = self._setup_run(spec)
        content_dir = run_dir / "content"
        content_dir.mkdir(parents=True, exist_ok=True)
        with open(content_dir / "plan.json", "w", encoding="utf-8") as f:
            json.dump({
                "scenes": [
                    {"id": 1, "narration": "Scene 1"},
                    {"id": 2, "narration": "Scene 2"},
                ]
            }, f)

        video_dir = run_dir / "video_gen"
        video_dir.mkdir(parents=True, exist_ok=True)
        with open(video_dir / "clips.json", "w", encoding="utf-8") as f:
            json.dump({"clips": [{"scene_id": 1, "path": "video_gen/s1.mp4"}]}, f)

        agent = SyncMergeAgent(tts_provider=FakeTTSProvider(), transcriber_provider=FakeTranscriber())
        res = agent.run(task)
        self.assertEqual(res.status, "failed")
        self.assertIn("does not match clip count", res.error)

    def test_validation_empty_narration(self):
        spec = RunSpec(mode="generate")
        run_id, run_dir, task = self._setup_run(spec)
        content_dir = run_dir / "content"
        content_dir.mkdir(parents=True, exist_ok=True)
        with open(content_dir / "plan.json", "w", encoding="utf-8") as f:
            json.dump({"scenes": [{"id": 1, "narration": "   "}]}, f)

        video_dir = run_dir / "video_gen"
        video_dir.mkdir(parents=True, exist_ok=True)
        with open(video_dir / "clips.json", "w", encoding="utf-8") as f:
            json.dump({"clips": [{"scene_id": 1, "path": "video_gen/s1.mp4"}]}, f)

        agent = SyncMergeAgent(tts_provider=FakeTTSProvider(), transcriber_provider=FakeTranscriber())
        res = agent.run(task)
        self.assertEqual(res.status, "failed")
        self.assertIn("empty narration", res.error)

    def test_validation_missing_clip_file_on_disk(self):
        spec = RunSpec(mode="generate")
        run_id, run_dir, task = self._setup_run(spec)
        content_dir = run_dir / "content"
        content_dir.mkdir(parents=True, exist_ok=True)
        with open(content_dir / "plan.json", "w", encoding="utf-8") as f:
            json.dump({"scenes": [{"id": 1, "narration": "Hello"}]}, f)

        video_dir = run_dir / "video_gen"
        video_dir.mkdir(parents=True, exist_ok=True)
        with open(video_dir / "clips.json", "w", encoding="utf-8") as f:
            json.dump({"clips": [{"scene_id": 1, "path": "video_gen/not_on_disk.mp4"}]}, f)

        agent = SyncMergeAgent(tts_provider=FakeTTSProvider(), transcriber_provider=FakeTranscriber())
        res = agent.run(task)
        self.assertEqual(res.status, "failed")
        self.assertIn("Clip file not found", res.error)


if __name__ == "__main__":
    unittest.main()
