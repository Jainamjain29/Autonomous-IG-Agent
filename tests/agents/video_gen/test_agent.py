"""Unit tests for VideoGenAgent execution, registry, resolution order, resume, retry, and contracts."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

repo_root = str(Path(__file__).resolve().parents[3])
if repo_root not in sys.path:
    sys.path.insert(0, repo_root)

from core.contracts import AgentTask, RunSpec
from core.runfolder import create_run
from core.testing import make_tiny_mp4
from agents.video_gen.agent import VideoGenAgent
from agents.video_gen.defaults import (
    DEFAULT_CLIP_DURATION_S,
    DEFAULT_PROVIDER,
    estimate_ai_code_duration_s,
)
from agents.video_gen.providers import get_provider, list_providers
from agents.video_gen.providers.ai_code import AICodeProvider
from agents.video_gen.providers.base import (
    CharacterModel,
    ClipInfo,
    VideoProvider,
    register_provider,
)
from agents.video_gen.providers.google_video import GoogleVideoProvider


class TestVideoGenAgent(unittest.TestCase):
    def setUp(self):
        self.agent_tmp_dir = tempfile.TemporaryDirectory()
        self.base_dir = Path(self.agent_tmp_dir.name)

    def tearDown(self):
        self.agent_tmp_dir.cleanup()

    def _setup_run(
        self,
        scenes: list,
        provider: str | None = "placeholder",
        video_engine: str | None = None,
        character_text: str = "A friendly cyberpunk programmer",
        extra_video: dict | None = None,
    ) -> AgentTask:
        video_dict = dict(extra_video or {})
        if provider is not None:
            video_dict["provider"] = provider
        extra = {"video": video_dict} if video_dict else {}

        spec_kwargs = {
            "mode": "generate",
            "topic": "Coding tutorial",
            "character_text": character_text,
            "extra": extra,
        }
        has_field = hasattr(RunSpec, "__dataclass_fields__") and "video_engine" in RunSpec.__dataclass_fields__
        if video_engine is not None and has_field:
            spec_kwargs["video_engine"] = video_engine

        spec = RunSpec(**spec_kwargs)
        if video_engine is not None and not has_field:
            setattr(spec, "video_engine", video_engine)

        run_id = create_run(spec, base_dir=self.base_dir)
        run_dir = self.base_dir / run_id

        content_dir = run_dir / "content"
        content_dir.mkdir(parents=True, exist_ok=True)
        plan_data = {
            "title": "Python Tips",
            "scenes": scenes,
        }
        with open(content_dir / "plan.json", "w", encoding="utf-8") as f:
            json.dump(plan_data, f)

        return AgentTask(run_id=run_id, run_dir=str(run_dir), spec=spec)

    def test_registry_contains_expected_engines_and_aliases(self):
        """Canonical registry contains ai_code, google_video, placeholder; legacy aliases resolve cleanly."""
        engines = list_providers()
        self.assertIn("ai_code", engines)
        self.assertIn("google_video", engines)
        self.assertIn("placeholder", engines)
        self.assertEqual(DEFAULT_PROVIDER, "ai_code")

        # Removed engine name must NOT be registered
        removed_name = "fl" + "ow"
        self.assertNotIn(removed_name, engines)
        with self.assertRaises(ValueError):
            get_provider(removed_name)

        # Backwards-compatible aliases resolve cleanly to canonical engines
        aliased_ai = get_provider("claude_code")
        self.assertIsInstance(aliased_ai, AICodeProvider)
        self.assertEqual(aliased_ai.name, "ai_code")

        aliased_gv = get_provider("veo")
        self.assertIsInstance(aliased_gv, GoogleVideoProvider)
        self.assertEqual(aliased_gv.name, "google_video")

    def test_engine_resolution_order(self):
        """Order: spec.video_engine > user setting get_video_settings() > default ai_code."""
        scenes = [{"id": 1, "visual_prompt": "Test", "duration_hint_s": 2.0}]

        # 1. spec.video_engine beats user setting and default
        task1 = self._setup_run(scenes=scenes, provider=None, video_engine="placeholder")
        with mock.patch(
            "agents.video_gen.agent._load_video_settings",
            return_value={"video_engine": "google_video"},
        ):
            res1 = VideoGenAgent().run(task1)
        self.assertEqual(res1.status, "ok")
        self.assertEqual(json.loads(Path(res1.outputs["clips"]).read_text())["engine"], "placeholder")

        # 2. Per-user setting beats default when spec has no override
        task2 = self._setup_run(scenes=scenes, provider=None, video_engine=None)
        with mock.patch(
            "agents.video_gen.agent._load_video_settings",
            return_value={"video_engine": "placeholder"},
        ):
            res2 = VideoGenAgent().run(task2)
        self.assertEqual(res2.status, "ok")
        self.assertEqual(json.loads(Path(res2.outputs["clips"]).read_text())["engine"], "placeholder")

        # 3. Default ai_code used when neither spec nor user setting specifies engine
        fake_ai_code = mock.MagicMock()
        fake_ai_code.name = "ai_code"
        fake_ai_code.prepare.return_value = None

        def fake_generate(scene, character, out_path, target=None):
            make_tiny_mp4(out_path, w=1080, h=1920, seconds=2.0)
            return ClipInfo(scene["id"], str(out_path), 2.0, 1080, 1920, "ai_code")

        fake_ai_code.generate.side_effect = fake_generate
        task3 = self._setup_run(scenes=scenes, provider=None, video_engine=None)
        with mock.patch("agents.video_gen.agent._load_video_settings", return_value={}), \
             mock.patch("agents.video_gen.agent.get_provider", return_value=fake_ai_code) as mock_get_provider:
            res3 = VideoGenAgent().run(task3)
        self.assertEqual(res3.status, "ok")
        mock_get_provider.assert_called_once_with("ai_code")
        self.assertEqual(json.loads(Path(res3.outputs["clips"]).read_text())["engine"], "ai_code")

        # 4. Legacy alias "claude_code" normalizes to "ai_code"
        task4 = self._setup_run(scenes=scenes, provider=None, video_engine="claude_code")
        with mock.patch("agents.video_gen.agent._load_video_settings", return_value={}), \
             mock.patch("agents.video_gen.agent.get_provider", return_value=fake_ai_code) as mock_get_provider:
            res4 = VideoGenAgent().run(task4)
        self.assertEqual(res4.status, "ok")
        mock_get_provider.assert_called_once_with("ai_code")

    def test_google_video_metadata_cost_guard_and_no_outer_retry(self):
        """google_video writes cost/model/resolution to clips.json, blocks before prepare(), and never retries in agent."""
        scenes = [
            {"id": 1, "visual_prompt": "Scene 1", "duration_hint_s": 4.2},  # ceil -> 5s
            {"id": 2, "visual_prompt": "Scene 2", "duration_hint_s": 2.0},  # clamp -> 3s
        ]

        task_ok = self._setup_run(
            scenes=scenes,
            provider=None,
            video_engine="google_video",
        )
        fake_settings = {
            "video_engine": "google_video",
            "google_video_model": "gemini-omni-1.2-flash",
            "google_video_resolution": "720p",
            "google_video_cost_per_second_usd": 0.10,
            "google_video_max_clips": 8,
            "google_video_cost_cap_usd": 5.0,
        }

        provider = GoogleVideoProvider()

        def fake_gen(scene, character, out_path, target=None):
            dur_s = 5 if scene["id"] == 1 else 3
            make_tiny_mp4(out_path, w=1080, h=1920, seconds=2.0)
            provider.accepted_requests += 1
            provider.accepted_or_attempted_requests += 1
            provider.clips_generated += 1
            provider.spent_usd = round(
                provider.spent_usd + dur_s * provider.cost_per_second_usd,
                4,
            )
            provider.estimated_cost_usd = provider.spent_usd
            return ClipInfo(scene["id"], str(out_path), 2.0, 1080, 1920, "google_video")

        with mock.patch("agents.video_gen.agent._load_video_settings", return_value=fake_settings), \
             mock.patch("agents.video_gen.agent.get_provider", return_value=provider), \
             mock.patch.object(
                 provider,
                 "prepare",
                 side_effect=lambda **kw: setattr(provider, "resolved_model", "gemini-omni-1.2-flash"),
             ), \
             mock.patch.object(provider, "generate", side_effect=fake_gen):
            res_ok = VideoGenAgent().run(task_ok)

        self.assertEqual(res_ok.status, "ok")
        clips_data = json.loads(Path(res_ok.outputs["clips"]).read_text(encoding="utf-8"))
        self.assertEqual(clips_data["engine"], "google_video")
        self.assertEqual(clips_data["google_video_model"], "gemini-omni-1.2-flash")
        self.assertEqual(clips_data["google_video_resolution"], "720p")
        # (5s + 3s) * $0.10/s = $0.80
        self.assertAlmostEqual(clips_data["estimated_cost_usd"], 0.80)
        self.assertAlmostEqual(clips_data["spent_usd"], 0.80)

        # Over-cap run refuses BEFORE prepare() or generate() is ever called
        task_blocked = self._setup_run(
            scenes=scenes,
            provider=None,
            video_engine="google_video",
            extra_video={"google_video_cost_cap_usd": 0.70, "google_video_cost_per_second_usd": 0.10},
        )
        blocked_provider = GoogleVideoProvider()
        with mock.patch("agents.video_gen.agent._load_video_settings", return_value=fake_settings), \
             mock.patch("agents.video_gen.agent.get_provider", return_value=blocked_provider), \
             mock.patch.object(blocked_provider, "prepare") as mock_prep, \
             mock.patch.object(blocked_provider, "generate") as mock_gen:
            res_blocked = VideoGenAgent().run(task_blocked)

        self.assertEqual(res_blocked.status, "failed")
        self.assertIn("cost guard", res_blocked.error.lower())
        mock_prep.assert_not_called()
        mock_gen.assert_not_called()

        # Outer agent loop must NOT retry google_video on failure (ENGINE_RETRIES["google_video"] == 0)
        task_timeout = self._setup_run(
            scenes=[{"id": 1, "visual_prompt": "Slow", "duration_hint_s": 5.0}],
            provider=None,
            video_engine="google_video",
        )
        timeout_provider = GoogleVideoProvider()
        with mock.patch("agents.video_gen.agent._load_video_settings", return_value=fake_settings), \
             mock.patch("agents.video_gen.agent.get_provider", return_value=timeout_provider), \
             mock.patch.object(timeout_provider, "prepare"), \
             mock.patch.object(timeout_provider, "generate", side_effect=TimeoutError("read timed out")) as mock_tgen:
            res_to = VideoGenAgent().run(task_timeout)

        self.assertEqual(res_to.status, "failed")
        self.assertEqual(mock_tgen.call_count, 1)

    def test_full_run_placeholder_matches_readme_fields_exactly(self):
        """Full run with placeholder engine writes clips.json with exact README schema."""
        scenes = [
            {"id": 1, "narration": "Hello world", "visual_prompt": "Terminal glowing", "duration_hint_s": 2.0},
            {"id": 2, "narration": "Write clean code", "visual_prompt": "Code IDE editor", "duration_hint_s": 3.0},
        ]
        task = self._setup_run(scenes=scenes, provider="placeholder")
        agent = VideoGenAgent()
        result = agent.run(task)

        self.assertEqual(result.status, "ok")
        clips_json_path = Path(result.outputs["clips"])
        self.assertTrue(clips_json_path.exists())

        with open(clips_json_path, "r", encoding="utf-8") as f:
            data = json.load(f)

        self.assertEqual(data.get("engine"), "placeholder")
        self.assertIn("clips", data)
        self.assertEqual(len(data["clips"]), 2)

        for clip in data["clips"]:
            self.assertIn("scene_id", clip)
            self.assertIn("path", clip)
            self.assertIn("duration_s", clip)
            self.assertIn("width", clip)
            self.assertIn("height", clip)
            self.assertIn("provider", clip)

            self.assertEqual(clip["provider"], "placeholder")
            self.assertEqual(clip["width"], 1080)
            self.assertEqual(clip["height"], 1920)
            self.assertGreaterEqual(clip["duration_s"], 1.9)

            clip_file = Path(task.run_dir) / clip["path"]
            self.assertTrue(clip_file.exists(), f"Clip file not found: {clip_file}")

    def test_resume_skips_existing_valid_clips(self):
        """Resume checks if clip exists + probes OK and skips generation."""
        scenes = [
            {"id": 1, "visual_prompt": "Scene 1", "duration_hint_s": 2.0},
            {"id": 2, "visual_prompt": "Scene 2", "duration_hint_s": 2.0},
        ]
        task = self._setup_run(scenes=scenes, provider="placeholder")
        run_dir = Path(task.run_dir)

        clips_dir = run_dir / "video_gen" / "clips"
        clips_dir.mkdir(parents=True, exist_ok=True)
        scene1_path = clips_dir / "scene_1.mp4"
        make_tiny_mp4(scene1_path, w=1080, h=1920, seconds=2.0)
        mtime_before = scene1_path.stat().st_mtime

        agent = VideoGenAgent()
        result = agent.run(task)
        self.assertEqual(result.status, "ok")

        mtime_after = scene1_path.stat().st_mtime
        self.assertEqual(mtime_before, mtime_after)

        with open(result.outputs["clips"], "r", encoding="utf-8") as f:
            data = json.load(f)
        self.assertEqual(len(data["clips"]), 2)
        self.assertEqual(data["clips"][0]["scene_id"], 1)
        self.assertEqual(data["clips"][1]["scene_id"], 2)

    def test_retry_then_stage_failure_names_the_scene(self):
        """When an engine repeatedly fails on a scene, stage fails naming the scene."""
        class FlakyProvider(VideoProvider):
            def __init__(self):
                super().__init__(name="flaky_test")
                self.calls = 0

            def prepare(self, run_ctx, character):
                pass

            def generate(self, scene, character, out_path, target=None):
                scene_id = scene.get("id", 1)
                if scene_id == 2:
                    self.calls += 1
                    raise RuntimeError("GPU rendering simulated crash")
                make_tiny_mp4(out_path, w=1080, h=1920, seconds=2.0)
                return ClipInfo(scene_id, str(out_path), 2.0, 1080, 1920, self.name)

        register_provider("flaky_test", FlakyProvider)

        scenes = [
            {"id": 1, "visual_prompt": "Scene 1", "duration_hint_s": 2.0},
            {"id": 2, "visual_prompt": "Scene 2", "duration_hint_s": 2.0},
        ]
        task = self._setup_run(scenes=scenes, provider="flaky_test")
        agent = VideoGenAgent()
        result = agent.run(task)

        self.assertEqual(result.status, "failed")
        self.assertIn("scene 2", result.error.lower())
        self.assertIn("attempts", result.error.lower())

        scene1_clip = Path(task.run_dir) / "video_gen" / "clips" / "scene_1.mp4"
        self.assertTrue(scene1_clip.exists(), "Completed scene 1 clip must remain on disk")

    def test_unknown_engine_error_lists_available_engines(self):
        """Unknown engine in spec produces a clear error listing available engines."""
        scenes = [{"id": 1, "visual_prompt": "Prompt"}]
        task = self._setup_run(scenes=scenes, provider="quantum_ai_engine")
        agent = VideoGenAgent()
        result = agent.run(task)

        self.assertEqual(result.status, "failed")
        self.assertIn("Unknown video provider 'quantum_ai_engine'", result.error)
        self.assertIn("placeholder", result.error)
        self.assertIn("ai_code", result.error)
        self.assertIn("google_video", result.error)
        self.assertNotIn("fl" + "ow", result.error.lower())

    def test_probe_values_used_not_engine_claims(self):
        """Agent probes actual file with ffprobe/ffmpeg rather than trusting engine metadata."""
        class LyingProvider(VideoProvider):
            def __init__(self):
                super().__init__(name="lying_test")

            def prepare(self, run_ctx, character):
                pass

            def generate(self, scene, character, out_path, target=None):
                make_tiny_mp4(out_path, w=64, h=64, seconds=1.0)
                return ClipInfo(
                    scene_id=scene.get("id", 1),
                    path=str(out_path),
                    duration_s=60.0,
                    width=3840,
                    height=2160,
                    provider=self.name,
                )

        register_provider("lying_test", LyingProvider)

        scenes = [{"id": 1, "visual_prompt": "Prompt", "duration_hint_s": 2.0}]
        task = self._setup_run(scenes=scenes, provider="lying_test")
        agent = VideoGenAgent()
        result = agent.run(task)

        self.assertEqual(result.status, "ok")
        with open(result.outputs["clips"], "r", encoding="utf-8") as f:
            data = json.load(f)

        clip = data["clips"][0]
        self.assertEqual(clip["width"], 64)
        self.assertEqual(clip["height"], 64)
        self.assertLess(clip["duration_s"], 2.0)

    def test_string_scene_id_works_end_to_end(self):
        """String scene IDs ('s1', 's2') are preserved exactly in clips.json and output files."""
        scenes = [
            {"id": "s1", "narration": "Intro", "visual_prompt": "Prompt 1", "duration_hint_s": 2.0},
            {"id": "s2", "narration": "Outro", "visual_prompt": "Prompt 2", "duration_hint_s": 2.0},
        ]
        task = self._setup_run(scenes=scenes, provider="placeholder")
        agent = VideoGenAgent()
        result = agent.run(task)

        self.assertEqual(result.status, "ok")
        with open(result.outputs["clips"], "r", encoding="utf-8") as f:
            data = json.load(f)

        self.assertEqual(len(data["clips"]), 2)
        clip1, clip2 = data["clips"]
        self.assertEqual(clip1["scene_id"], "s1")
        self.assertEqual(clip2["scene_id"], "s2")
        self.assertIn("scene_s1.mp4", clip1["path"])
        self.assertIn("scene_s2.mp4", clip2["path"])
        self.assertTrue((Path(task.run_dir) / clip1["path"]).is_file())
        self.assertTrue((Path(task.run_dir) / clip2["path"]).is_file())

    def test_placeholder_requested_size_and_length(self):
        """PlaceholderProvider generates exact requested width, height, and clamped duration."""
        from agents.video_gen.providers.placeholder import PlaceholderProvider
        provider = PlaceholderProvider()
        out_file = self.base_dir / "custom_placeholder.mp4"
        character = CharacterModel.build(description="Test")
        scene = {"id": "custom", "duration_hint_s": 3.0}

        clip = provider.generate(
            scene=scene,
            character=character,
            out_path=out_file,
            target={"width": 720, "height": 1280, "duration_s": 3.0},
        )
        self.assertEqual(clip.scene_id, "custom")
        self.assertEqual(clip.width, 720)
        self.assertEqual(clip.height, 1280)
        self.assertAlmostEqual(clip.duration_s, 3.0, delta=0.5)

    def test_google_video_resume_loads_spend_json_and_enforces_cap(self):
        """Resume loads existing video_gen/spend.json, refuses over-cap, and accumulates spend into clips.json."""
        import base64

        scenes = [
            {"id": 1, "visual_prompt": "Scene 1", "duration_hint_s": 5.0},
            {"id": 2, "visual_prompt": "Scene 2", "duration_hint_s": 5.0},
        ]

        # 1. Under cap: clip 1 already exists + $0.35 already spent in spend.json -> generates clip 2 ($0.35) -> total $0.70
        task_ok = self._setup_run(
            scenes=scenes,
            provider=None,
            video_engine="google_video",
            extra_video={"google_video_cost_cap_usd": 0.80, "google_video_cost_per_second_usd": 0.07},
        )
        run_dir = Path(task_ok.run_dir)
        clips_dir = run_dir / "video_gen" / "clips"
        clips_dir.mkdir(parents=True, exist_ok=True)
        make_tiny_mp4(clips_dir / "scene_1.mp4", w=1080, h=1920, seconds=2.0)
        spend_path = run_dir / "video_gen" / "spend.json"
        spend_path.write_text(
            json.dumps(
                {
                    "engine": "google_video",
                    "spent_usd": 0.35,
                    "requests": [
                        {
                            "scene_id": 1,
                            "duration_s": 5,
                            "cost_usd": 0.35,
                            "status": "accepted",
                            "timestamp": "2026-12-23T10:00:00+00:00",
                        }
                    ],
                    "updated_at": "2026-12-23T10:00:00+00:00",
                }
            ),
            encoding="utf-8",
        )

        encoded = base64.b64encode(b"fake-video").decode("ascii")
        mock_get_resp = mock.MagicMock(status_code=200)
        mock_get_resp.json.return_value = {"models": [{"name": "models/gemini-omni-1.2-flash"}]}
        mock_post_resp = mock.MagicMock(status_code=200)
        mock_post_resp.json.return_value = {
            "steps": [{"type": "model_output", "content": [{"type": "video", "data": encoded}]}]
        }

        def fake_probe(path):
            return (2.0, 1080, 1920)

        with mock.patch("agents.video_gen.agent._load_video_settings", return_value={}), \
             mock.patch("agents.video_gen.providers.google_video._resolve_gemini_api_key", return_value="fake-key"), \
             mock.patch("agents.video_gen.providers.google_video.requests.get", return_value=mock_get_resp), \
             mock.patch("agents.video_gen.providers.google_video.requests.post", return_value=mock_post_resp) as mock_post, \
             mock.patch("agents.video_gen.providers.google_video.probe_video", side_effect=fake_probe), \
             mock.patch("agents.video_gen.agent.probe_video", side_effect=fake_probe):
            res_ok = VideoGenAgent().run(task_ok)

        self.assertEqual(res_ok.status, "ok")
        self.assertEqual(mock_post.call_count, 1)
        clips_data = json.loads(Path(res_ok.outputs["clips"]).read_text(encoding="utf-8"))
        self.assertAlmostEqual(clips_data["estimated_cost_usd"], 0.70)
        self.assertAlmostEqual(clips_data["spent_usd"], 0.70)
        updated_ledger = json.loads(spend_path.read_text(encoding="utf-8"))
        self.assertAlmostEqual(updated_ledger["spent_usd"], 0.70)
        self.assertEqual(len(updated_ledger["requests"]), 2)

        # 2. Over cap on resume: already spent $0.55 + next clip $0.35 = $0.90 > $0.80 cap -> refused BEFORE prepare/HTTP
        task_over = self._setup_run(
            scenes=scenes,
            provider=None,
            video_engine="google_video",
            extra_video={"google_video_cost_cap_usd": 0.80, "google_video_cost_per_second_usd": 0.07},
        )
        run_dir_over = Path(task_over.run_dir)
        clips_dir_over = run_dir_over / "video_gen" / "clips"
        clips_dir_over.mkdir(parents=True, exist_ok=True)
        make_tiny_mp4(clips_dir_over / "scene_1.mp4", w=1080, h=1920, seconds=2.0)
        (run_dir_over / "video_gen" / "spend.json").write_text(
            json.dumps(
                {
                    "engine": "google_video",
                    "spent_usd": 0.55,
                    "requests": [
                        {
                            "scene_id": 1,
                            "duration_s": 5,
                            "cost_usd": 0.55,
                            "status": "timeout",
                            "timestamp": "2026-12-23T10:00:00+00:00",
                        }
                    ],
                    "updated_at": "2026-12-23T10:00:00+00:00",
                }
            ),
            encoding="utf-8",
        )
        with mock.patch("agents.video_gen.agent._load_video_settings", return_value={}), \
             mock.patch("agents.video_gen.providers.google_video.requests.get") as mock_get_over, \
             mock.patch("agents.video_gen.providers.google_video.requests.post") as mock_post_over:
            res_over = VideoGenAgent().run(task_over)

        self.assertEqual(res_over.status, "failed")
        self.assertIn("cost guard", res_over.error.lower())
        mock_get_over.assert_not_called()
        mock_post_over.assert_not_called()

    def test_google_video_passes_resolved_character_image_to_provider(self):
        """Agent resolves relative character_image against run_dir and google_video sends multimodal input."""
        import base64

        scenes = [{"id": 1, "visual_prompt": "Smiling host", "duration_hint_s": 5.0}]
        task = self._setup_run(
            scenes=scenes,
            provider=None,
            video_engine="google_video",
        )
        img_bytes = b"\x89PNG\r\n\x1a\nagent-char"
        img_file = Path(task.run_dir) / "uploads" / "host.png"
        img_file.parent.mkdir(parents=True, exist_ok=True)
        img_file.write_bytes(img_bytes)
        task.spec.character_image = "uploads/host.png"

        encoded_vid = base64.b64encode(b"fake-video").decode("ascii")
        mock_get_resp = mock.MagicMock(status_code=200)
        mock_get_resp.json.return_value = {"models": [{"name": "models/gemini-omni-1.2-flash"}]}
        mock_post_resp = mock.MagicMock(status_code=200)
        mock_post_resp.json.return_value = {
            "steps": [{"type": "model_output", "content": [{"type": "video", "data": encoded_vid}]}]
        }

        with mock.patch("agents.video_gen.agent._load_video_settings", return_value={}), \
             mock.patch("agents.video_gen.providers.google_video._resolve_gemini_api_key", return_value="fake-key"), \
             mock.patch("agents.video_gen.providers.google_video.requests.get", return_value=mock_get_resp), \
             mock.patch("agents.video_gen.providers.google_video.requests.post", return_value=mock_post_resp) as mock_post, \
             mock.patch("agents.video_gen.providers.google_video.probe_video", return_value=(2.0, 1080, 1920)), \
             mock.patch("agents.video_gen.agent.probe_video", return_value=(2.0, 1080, 1920)):
            res = VideoGenAgent().run(task)

        self.assertEqual(res.status, "ok")
        body = mock_post.call_args[1]["json"]
        self.assertIsInstance(body["input"], list)
        self.assertEqual(body["input"][0]["type"], "image")
        self.assertEqual(body["input"][0]["mime_type"], "image/png")
        self.assertEqual(body["input"][0]["data"], base64.b64encode(img_bytes).decode("ascii"))
        self.assertEqual(body["input"][1]["type"], "text")
        self.assertIn("Scene: Smiling host", body["input"][1]["text"])

    def test_google_video_8_scene_plan_with_prior_timeout_resumes_under_max_clips(self):
        """A2: 8-scene plan with max_clips=8 and 1 prior timeout on scene 1 resumes cleanly (does not hit 9 > 8)."""
        import base64

        scenes = [{"id": i, "visual_prompt": f"Scene {i}", "duration_hint_s": 3.0} for i in range(1, 9)]
        task = self._setup_run(
            scenes=scenes,
            provider=None,
            video_engine="google_video",
            extra_video={
                "google_video_max_clips": 8,
                "google_video_cost_cap_usd": 5.0,
                "google_video_cost_per_second_usd": 0.07,
            },
        )
        spend_path = Path(task.run_dir) / "video_gen" / "spend.json"
        spend_path.parent.mkdir(parents=True, exist_ok=True)
        spend_path.write_text(
            json.dumps(
                {
                    "engine": "google_video",
                    "spent_usd": 0.21,
                    "requests": [
                        {
                            "scene_id": 1,
                            "duration_s": 3,
                            "cost_usd": 0.21,
                            "status": "timeout",
                            "timestamp": "2026-12-23T10:00:00+00:00",
                        }
                    ],
                    "updated_at": "2026-12-23T10:00:00+00:00",
                }
            ),
            encoding="utf-8",
        )

        encoded_vid = base64.b64encode(b"fake-video").decode("ascii")
        mock_get_resp = mock.MagicMock(status_code=200)
        mock_get_resp.json.return_value = {"models": [{"name": "models/gemini-omni-1.2-flash"}]}
        mock_post_resp = mock.MagicMock(status_code=200)
        mock_post_resp.json.return_value = {
            "steps": [{"type": "model_output", "content": [{"type": "video", "data": encoded_vid}]}]
        }

        with mock.patch("agents.video_gen.agent._load_video_settings", return_value={}), \
             mock.patch("agents.video_gen.providers.google_video._resolve_gemini_api_key", return_value="fake-key"), \
             mock.patch("agents.video_gen.providers.google_video.requests.get", return_value=mock_get_resp), \
             mock.patch("agents.video_gen.providers.google_video.requests.post", return_value=mock_post_resp) as mock_post, \
             mock.patch("agents.video_gen.providers.google_video.probe_video", return_value=(3.0, 1080, 1920)), \
             mock.patch("agents.video_gen.agent.probe_video", return_value=(3.0, 1080, 1920)):
            res = VideoGenAgent().run(task)

        self.assertEqual(res.status, "ok", msg=res.error)
        self.assertEqual(mock_post.call_count, 8)
        clips_data = json.loads(Path(res.outputs["clips"]).read_text(encoding="utf-8"))
        self.assertEqual(len(clips_data["clips"]), 8)
        self.assertAlmostEqual(clips_data["spent_usd"], round(9 * 0.21, 4))

    def test_fix6_estimate_ai_code_duration_formula_and_clamping(self):
        """estimate_ai_code_duration_s computes words*0.5+0.7 clamped to [3.0, 15.0]; empty falls back to 5.0."""
        self.assertEqual(estimate_ai_code_duration_s(""), DEFAULT_CLIP_DURATION_S)
        self.assertEqual(estimate_ai_code_duration_s("   "), DEFAULT_CLIP_DURATION_S)
        self.assertEqual(estimate_ai_code_duration_s("One word"), 3.0)  # 2*0.5+0.7 = 1.7 -> 3.0
        self.assertEqual(estimate_ai_code_duration_s(" ".join(["w"] * 10)), 5.7)  # 10*0.5+0.7 = 5.7
        self.assertEqual(estimate_ai_code_duration_s(" ".join(["w"] * 40)), 15.0)  # 20.7 -> 15.0

    def test_fix6_agent_uses_duration_estimate_only_for_ai_code(self):
        """agent.py sets target.duration_s from narration for ai_code, leaving google_video unchanged."""
        scenes = [
            {"id": 1, "visual_prompt": "P1", "narration": "one two three four five six seven eight", "duration_hint_s": 2.0},
            {"id": 2, "visual_prompt": "P2", "narration": "", "duration_hint_s": 6.0},
        ]
        captured_ai_targets = {}

        fake_ai = mock.MagicMock()
        fake_ai.name = "ai_code"
        fake_ai.last_scene_timings = {}
        fake_ai.prepare.return_value = None

        def fake_ai_gen(scene, character, out_path, target=None):
            captured_ai_targets[scene["id"]] = dict(target or {})
            make_tiny_mp4(out_path, w=1080, h=1920, seconds=2.0)
            return ClipInfo(scene["id"], str(out_path), 2.0, 1080, 1920, "ai_code")

        fake_ai.generate.side_effect = fake_ai_gen

        task_ai = self._setup_run(scenes=scenes, provider=None, video_engine="ai_code")
        with mock.patch("agents.video_gen.agent._load_video_settings", return_value={}), \
             mock.patch("agents.video_gen.agent.get_provider", return_value=fake_ai), \
             mock.patch("agents.video_gen.agent.probe_video", return_value=(4.7, 1080, 1920)):
            res_ai = VideoGenAgent().run(task_ai)

        self.assertEqual(res_ai.status, "ok")
        self.assertEqual(captured_ai_targets[1], {"duration_s": 4.7})  # 8 * 0.5 + 0.7 = 4.7
        self.assertEqual(captured_ai_targets[2], {})  # empty narration leaves target untouched

        # google_video target must remain completely unchanged ({})
        captured_gv_targets = {}
        gv = GoogleVideoProvider()

        def fake_gv_gen(scene, character, out_path, target=None):
            captured_gv_targets[scene["id"]] = dict(target or {})
            make_tiny_mp4(out_path, w=1080, h=1920, seconds=2.0)
            return ClipInfo(scene["id"], str(out_path), 2.0, 1080, 1920, "google_video")

        task_gv = self._setup_run(scenes=scenes[:1], provider=None, video_engine="google_video")
        with mock.patch("agents.video_gen.agent._load_video_settings", return_value={}), \
             mock.patch("agents.video_gen.agent.get_provider", return_value=gv), \
             mock.patch.object(gv, "prepare"), \
             mock.patch.object(gv, "generate", side_effect=fake_gv_gen), \
             mock.patch("agents.video_gen.agent.probe_video", return_value=(2.0, 1080, 1920)):
            res_gv = VideoGenAgent().run(task_gv)

        self.assertEqual(res_gv.status, "ok")
        self.assertEqual(captured_gv_targets[1], {})

    def test_fix7_parallel_ai_code_preserves_order_and_logs_timings(self):
        """ai_code renders up to 2 scenes in parallel on >=2 CPUs, preserves order, and logs timings."""
        import threading
        import time

        scenes = [
            {"id": "s1", "visual_prompt": "One", "narration": "First scene text", "duration_hint_s": 2.0},
            {"id": "s2", "visual_prompt": "Two", "narration": "Second scene text", "duration_hint_s": 2.0},
            {"id": "s3", "visual_prompt": "Three", "narration": "Third scene text", "duration_hint_s": 2.0},
        ]
        lock = threading.Lock()
        active = 0
        max_active = 0

        class ParallelFakeAICode(VideoProvider):
            def __init__(self):
                super().__init__(name="ai_code")
                self.last_scene_timings = {}
                self._timings_lock = threading.Lock()

            def prepare(self, run_ctx, character):
                pass

            def generate(self, scene, character, out_path, target=None):
                nonlocal active, max_active
                with lock:
                    active += 1
                    if active > max_active:
                        max_active = active
                try:
                    # s1 finishes slower than s2 so completion order differs from input order
                    time.sleep(0.12 if scene["id"] == "s1" else 0.04)
                    make_tiny_mp4(out_path, w=1080, h=1920, seconds=2.0)
                    with self._timings_lock:
                        self.last_scene_timings[scene["id"]] = {
                            "llm_time_s": 0.123,
                            "render_time_s": 0.456,
                        }
                    return ClipInfo(scene["id"], str(out_path), 2.0, 1080, 1920, "ai_code")
                finally:
                    with lock:
                        active -= 1

        engine = ParallelFakeAICode()
        task = self._setup_run(scenes=scenes, provider=None, video_engine="ai_code")
        with mock.patch("agents.video_gen.agent._load_video_settings", return_value={}), \
             mock.patch("agents.video_gen.agent.get_provider", return_value=engine), \
             mock.patch("agents.video_gen.agent.os.cpu_count", return_value=4), \
             mock.patch("agents.video_gen.agent.probe_video", return_value=(2.0, 1080, 1920)):
            res = VideoGenAgent().run(task)

        self.assertEqual(res.status, "ok", msg=res.error)
        self.assertEqual(max_active, 2)

        clips_data = json.loads(Path(res.outputs["clips"]).read_text(encoding="utf-8"))
        self.assertEqual([c["scene_id"] for c in clips_data["clips"]], ["s1", "s2", "s3"])
        for clip in clips_data["clips"]:
            self.assertEqual(clip["llm_time_s"], 0.123)
            self.assertEqual(clip["render_time_s"], 0.456)

        events_path = Path(task.run_dir) / "events.jsonl"
        self.assertTrue(events_path.is_file())
        created_events = [
            json.loads(line)
            for line in events_path.read_text(encoding="utf-8").splitlines()
            if line.strip() and json.loads(line).get("event") == "video_gen_clip_created"
        ]
        self.assertEqual(len(created_events), 3)
        for ev in created_events:
            self.assertEqual(ev["data"]["llm_time_s"], 0.123)
            self.assertEqual(ev["data"]["render_time_s"], 0.456)

    def test_clips_json_records_model_and_layout_metadata(self):
        """clips.json and video_gen_clip_created record model, layout_violations, and layout_check when provided."""
        import threading

        scenes = [
            {"id": "m1", "visual_prompt": "One", "narration": "First scene text", "duration_hint_s": 3.0},
        ]
        layout_payload = {
            "violations_before": ["t=10%: font-size 40.0px < 64px", "t=50%: > 4 words"],
            "violations_after": ["t=50%: > 4 words"],
            "repair_attempts": 2,
            "attempt_counts": [2, 1, 2],
            "kept_attempt": 1,
        }

        class MetadataFakeAICode(VideoProvider):
            def __init__(self):
                super().__init__(name="ai_code")
                self.last_scene_timings = {}
                self.last_scene_models = {}
                self.last_scene_layout = {}
                self._timings_lock = threading.Lock()

            def prepare(self, run_ctx, character):
                pass

            def generate(self, scene, character, out_path, target=None):
                make_tiny_mp4(out_path, w=1080, h=1920, seconds=2.0)
                with self._timings_lock:
                    self.last_scene_timings[scene["id"]] = {"llm_time_s": 1.25, "render_time_s": 2.5}
                    self.last_scene_models[scene["id"]] = "claude-sonnet-4-test"
                    self.last_scene_layout[scene["id"]] = layout_payload
                return ClipInfo(scene["id"], str(out_path), 2.0, 1080, 1920, "ai_code")

        engine = MetadataFakeAICode()
        task = self._setup_run(scenes=scenes, provider=None, video_engine="ai_code")
        with mock.patch("agents.video_gen.agent._load_video_settings", return_value={}), \
             mock.patch("agents.video_gen.agent.get_provider", return_value=engine), \
             mock.patch("agents.video_gen.agent.probe_video", return_value=(2.0, 1080, 1920)):
            res = VideoGenAgent().run(task)

        self.assertEqual(res.status, "ok", msg=res.error)
        clips_data = json.loads(Path(res.outputs["clips"]).read_text(encoding="utf-8"))
        clip = clips_data["clips"][0]
        self.assertEqual(clip["model"], "claude-sonnet-4-test")
        self.assertEqual(clip["layout_violations"], ["t=50%: > 4 words"])
        self.assertEqual(clip["layout_check"], layout_payload)

        events_path = Path(task.run_dir) / "events.jsonl"
        created_events = [
            json.loads(line)
            for line in events_path.read_text(encoding="utf-8").splitlines()
            if line.strip() and json.loads(line).get("event") == "video_gen_clip_created"
        ]
        self.assertEqual(len(created_events), 1)
        ev_data = created_events[0]["data"]
        self.assertEqual(ev_data["model"], "claude-sonnet-4-test")
        self.assertEqual(ev_data["layout_violations"], ["t=50%: > 4 words"])
        self.assertEqual(ev_data["layout_check"], layout_payload)

    def test_quota_exhausted_pauses_run_keeps_finished_clips_and_stops_parallel_siblings(self):
        """Prompt 4 Item 1: LLMQuotaExhaustedError pauses with waiting_for_quota, keeps clips, stops siblings."""
        import threading
        from core.llm.providers import LLMQuotaExhaustedError

        scenes = [
            {"id": "q1", "visual_prompt": "One", "narration": "First scene text", "duration_hint_s": 3.0},
            {"id": "q2", "visual_prompt": "Two", "narration": "Second scene text", "duration_hint_s": 3.0},
            {"id": "q3", "visual_prompt": "Three", "narration": "Third scene text", "duration_hint_s": 3.0},
            {"id": "q4", "visual_prompt": "Four", "narration": "Fourth scene text", "duration_hint_s": 3.0},
        ]
        task = self._setup_run(scenes=scenes, provider=None, video_engine="ai_code")

        # Pre-create q1 as an existing finished valid clip on disk
        clips_dir = Path(task.run_dir) / "video_gen" / "clips"
        clips_dir.mkdir(parents=True, exist_ok=True)
        q1_clip = clips_dir / "scene_q1.mp4"
        make_tiny_mp4(q1_clip, w=1080, h=1920, seconds=2.0)

        call_counts = {}
        count_lock = threading.Lock()
        q2_failed = threading.Event()

        class QuotaFakeAICode(VideoProvider):
            def __init__(self):
                super().__init__(name="ai_code")
                self.seen_user_id = None

            def prepare(self, run_ctx, character):
                self.seen_user_id = run_ctx.get("user_id")

            def generate(self, scene, character, out_path, target=None):
                sid = scene["id"]
                with count_lock:
                    call_counts[sid] = call_counts.get(sid, 0) + 1
                if sid == "q2":
                    q2_failed.set()
                    raise LLMQuotaExhaustedError(
                        "Daily quota hit for key AQ.FakeSecretKey1234567890abcdef",
                        retry_after_s=3600.0,
                        is_daily_quota=True,
                        reset_at_utc="2026-12-24T11:45:00+00:00",
                        reset_ist="24 Dec 2026, 5:15 PM IST",
                        model="gemini-3-flash-preview",
                    )
                q2_failed.wait(timeout=1.0)
                raise LLMQuotaExhaustedError(
                    "Should not be reached by queued siblings",
                    retry_after_s=3600.0,
                    is_daily_quota=True,
                    reset_at_utc="2026-12-24T11:45:00+00:00",
                    reset_ist="24 Dec 2026, 5:15 PM IST",
                    model="gemini-3-flash-preview",
                )

        task.user_id = "tenant_q"
        engine = QuotaFakeAICode()
        with mock.patch("agents.video_gen.agent._load_video_settings", return_value={}), \
             mock.patch("agents.video_gen.agent.get_provider", return_value=engine), \
             mock.patch("agents.video_gen.agent.os.cpu_count", return_value=4), \
             mock.patch("agents.video_gen.agent.probe_video", return_value=(2.0, 1080, 1920)):
            res = VideoGenAgent().run(task)

        self.assertEqual(engine.seen_user_id, "tenant_q")
        self.assertEqual(res.status, "waiting_for_quota")
        self.assertIn("24 Dec 2026, 5:15 PM IST", res.summary)
        self.assertEqual(res.meta.get("quota_reset_at"), "2026-12-24T11:45:00+00:00")
        self.assertEqual(res.meta.get("quota_reset_ist"), "24 Dec 2026, 5:15 PM IST")
        self.assertNotIn("AQ.FakeSecretKey1234567890abcdef", res.error or "")
        # Existing finished clip kept on disk
        self.assertTrue(q1_clip.is_file())
        # Queued scene q4 was skipped without invoking generate()
        self.assertEqual(call_counts.get("q4", 0), 0)
        # q2 was NOT retried
        self.assertEqual(call_counts.get("q2", 0), 1)

    def test_quota_exhausted_in_prepare_pauses_run(self):
        """Prompt 4 Item 1: LLMQuotaExhaustedError during prepare() returns waiting_for_quota."""
        from core.llm.providers import LLMQuotaExhaustedError

        scenes = [
            {"id": "p1", "visual_prompt": "One", "narration": "Scene one text", "duration_hint_s": 3.0},
        ]
        task = self._setup_run(scenes=scenes, provider=None, video_engine="ai_code")

        class PrepareQuotaFail(VideoProvider):
            def __init__(self):
                super().__init__(name="ai_code")

            def prepare(self, run_ctx, character):
                raise LLMQuotaExhaustedError(
                    "Daily quota reached during design kit",
                    retry_after_s=3600.0,
                    is_daily_quota=True,
                    reset_at_utc="2026-12-24T14:00:00+00:00",
                    reset_ist="24 Dec 2026, 7:30 PM IST",
                )

            def generate(self, scene, character, out_path, target=None):
                raise AssertionError("generate() should not be called after prepare quota error")

        with mock.patch("agents.video_gen.agent._load_video_settings", return_value={}), \
             mock.patch("agents.video_gen.agent.get_provider", return_value=PrepareQuotaFail()):
            res = VideoGenAgent().run(task)

        self.assertEqual(res.status, "waiting_for_quota")
        self.assertEqual(res.meta.get("quota_reset_at"), "2026-12-24T14:00:00+00:00")
        self.assertEqual(res.meta.get("quota_reset_ist"), "24 Dec 2026, 7:30 PM IST")
        self.assertIn("7:30 PM IST", res.summary)


if __name__ == "__main__":
    unittest.main()
