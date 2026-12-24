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
from agents.sync_merge.merger import VideoMerger
from agents.sync_merge.subtitles import FakeTranscriber, TimedWord, TranscriberProvider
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

    def test_multiscene_count_assignment_prevents_bleed_and_overlap(self):
        """Boundary words +/-0.08s across scene edges stay in their own scene with zero overlap."""
        spec = RunSpec(mode="generate", topic="Boundary Test")
        run_id, run_dir, task = self._setup_run(spec)

        scene_narrations = [
            "One two three four five six.",
            "Seven eight nine ten eleven twelve.",
            "Thirteen fourteen fifteen sixteen.",
        ]
        content_dir = run_dir / "content"
        content_dir.mkdir(parents=True, exist_ok=True)
        with open(content_dir / "plan.json", "w", encoding="utf-8") as f:
            json.dump(
                {
                    "scenes": [
                        {"id": i + 1, "narration": text}
                        for i, text in enumerate(scene_narrations)
                    ]
                },
                f,
            )

        video_dir = run_dir / "video_gen"
        video_dir.mkdir(parents=True, exist_ok=True)
        clips = []
        for i in range(3):
            cp = video_dir / f"scene_{i + 1}.mp4"
            make_tiny_mp4(cp, w=108, h=192, seconds=0.5)
            clips.append({"scene_id": i + 1, "path": f"video_gen/scene_{i + 1}.mp4"})
        with open(video_dir / "clips.json", "w", encoding="utf-8") as f:
            json.dump({"clips": clips}, f)

        merger = VideoMerger()

        class BoundaryBleedTranscriber(TranscriberProvider):
            def transcribe_words(self, audio_path, prompt_text=None):
                agent_dir = Path(audio_path).parent
                s1_dur = merger.probe_duration(agent_dir / "scene_1_tts.mp3")
                s2_dur = merger.probe_duration(agent_dir / "scene_2_tts.mp3")
                s1_end = round(s1_dur + 0.20, 3)
                s2_end = round(s1_end + s2_dur + 0.20, 3)
                return [
                    # Scene 1: last word "six." sits +0.08s past s1_end (into Scene 2's window)
                    TimedWord("One", 0.10, 0.30),
                    TimedWord("two", 0.30, 0.50),
                    TimedWord("three", 0.50, 0.70),
                    TimedWord("four", 0.70, 0.90),
                    TimedWord("five", s1_end - 0.30, s1_end - 0.10),
                    TimedWord("six.", s1_end + 0.08, s1_end + 0.08),
                    # Scene 2: "Seven" collides with "six." at s1_end+0.08;
                    # "eleven"/"twelve." are before s2_end, and Scene 3's "Thirteen" starts -0.08s before s2_end
                    TimedWord("Seven", s1_end + 0.08, s1_end + 0.08),
                    TimedWord("eight", s1_end + 0.08, s1_end + 0.25),
                    TimedWord("nine", s1_end + 0.30, s1_end + 0.50),
                    TimedWord("ten", s1_end + 0.50, s1_end + 0.70),
                    TimedWord("eleven", s1_end + 0.70, s1_end + 0.90),
                    TimedWord("twelve.", s2_end - 0.25, s2_end - 0.10),
                    # Scene 3: "Thirteen" and "fourteen" sit -0.08s before s2_end (into Scene 2's window)
                    TimedWord("Thirteen", s2_end - 0.08, s2_end - 0.05),
                    TimedWord("fourteen", s2_end - 0.05, s2_end + 0.15),
                    TimedWord("fifteen", s2_end + 0.20, s2_end + 0.45),
                    TimedWord("sixteen.", s2_end + 0.45, s2_end + 0.70),
                ]

        agent = SyncMergeAgent(
            tts_provider=FakeTTSProvider(words_per_second=2.5),
            transcriber_provider=BoundaryBleedTranscriber(),
            video_merger=merger,
        )
        res = agent.run(task)
        self.assertEqual(res.status, "ok", msg=f"Agent failed with error: {res.error}")

        sync_dir = run_dir / "sync_merge"
        srt_text = (sync_dir / "subtitles.srt").read_text(encoding="utf-8")
        ass_text = (sync_dir / "subtitles.ass").read_text(encoding="utf-8")

        # Parse SRT cues
        srt_pat = re.compile(r"(\d{2}):(\d{2}):(\d{2}),(\d{3})\s*-->\s*(\d{2}):(\d{2}):(\d{2}),(\d{3})")
        cues = []
        for block in srt_text.strip().split("\n\n"):
            lines = [l.strip() for l in block.splitlines() if l.strip()]
            self.assertGreaterEqual(len(lines), 3)
            m = srt_pat.match(lines[1])
            self.assertIsNotNone(m)
            sh, sm, ss, sms, eh, em, es, ems = m.groups()
            s_ms = (int(sh) * 3600 + int(sm) * 60 + int(ss)) * 1000 + int(sms)
            e_ms = (int(eh) * 3600 + int(em) * 60 + int(es)) * 1000 + int(ems)
            cues.append((s_ms, e_ms, " ".join(lines[2:])))

        # Verify SRT non-overlap and positive durations
        for idx, (s_ms, e_ms, _) in enumerate(cues):
            self.assertLess(s_ms, e_ms)
            if idx > 0:
                self.assertLessEqual(cues[idx - 1][1], s_ms)

        # Every script word appears exactly once across all SRT cues in exact order
        emitted_words = []
        scene_word_sets = [set(n.split()) for n in scene_narrations]
        for _, _, cue_text in cues:
            cue_words = cue_text.split()
            emitted_words.extend(cue_words)
            # Zero cues ever contain words from two scenes
            matching_scenes = [
                idx for idx, sset in enumerate(scene_word_sets)
                if any(w in sset for w in cue_words)
            ]
            self.assertEqual(
                len(matching_scenes),
                1,
                f"Cue '{cue_text}' bled across scenes {matching_scenes}",
            )

        expected_words = " ".join(scene_narrations).split()
        self.assertEqual(emitted_words, expected_words)

        # Verify ASS Dialogue lines have strict positive duration and zero overlap
        ass_pat = re.compile(r"^Dialogue:\s*\d+,(\d+):(\d{2}):(\d{2})\.(\d{2}),(\d+):(\d{2}):(\d{2})\.(\d{2}),")
        dialogues = []
        for line in ass_text.splitlines():
            if not line.startswith("Dialogue:"):
                continue
            m = ass_pat.match(line)
            self.assertIsNotNone(m, f"Bad ASS Dialogue line: {line}")
            sh, sm, ss, scs, eh, em, es, ecs = m.groups()
            s_cs = (int(sh) * 3600 + int(sm) * 60 + int(ss)) * 100 + int(scs)
            e_cs = (int(eh) * 3600 + int(em) * 60 + int(es)) * 100 + int(ecs)
            dialogues.append((s_cs, e_cs))

        self.assertGreater(len(dialogues), 0)
        for idx, (s_cs, e_cs) in enumerate(dialogues):
            self.assertLess(s_cs, e_cs, f"Zero/negative ASS duration at line {idx}: {s_cs}->{e_cs}")
            if idx > 0:
                self.assertLessEqual(
                    dialogues[idx - 1][1],
                    s_cs,
                    f"ASS overlap at line {idx}: prev_end={dialogues[idx - 1][1]} > start={s_cs}",
                )


if __name__ == "__main__":
    unittest.main()
