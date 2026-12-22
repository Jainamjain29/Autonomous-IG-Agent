"""Unit tests for VeoProvider using mocked requests (no network or real API keys)."""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

repo_root = str(Path(__file__).resolve().parents[3])
if repo_root not in sys.path:
    sys.path.insert(0, repo_root)

from agents.video_gen.providers import veo as veo_module
from agents.video_gen.providers.base import CharacterModel
from agents.video_gen.providers.veo import VeoProvider, check_veo_cost_cap, list_veo_models


def _make_response(status_code: int = 200, json_data=None, content: bytes = b"", text: str = ""):
    resp = mock.MagicMock()
    resp.status_code = status_code
    resp.json.return_value = json_data if json_data is not None else {}
    resp.content = content
    resp.text = text
    return resp


class TestVeoProvider(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.run_dir = Path(self.tmp_dir.name)
        self.agent_dir = self.run_dir / "video_gen"
        self.agent_dir.mkdir(parents=True, exist_ok=True)
        self.character = CharacterModel.build(description="Minimalist tech guide")

    def tearDown(self):
        self.tmp_dir.cleanup()

    @mock.patch("agents.video_gen.providers.veo.requests.get")
    def test_list_veo_models_filters_and_strips_prefix(self, mock_get):
        """list_veo_models returns only Veo models with leading 'models/' stripped."""
        mock_get.return_value = _make_response(
            200,
            json_data={
                "models": [
                    {"name": "models/gemini-2.5-flash"},
                    {"name": "models/veo-alpha-test"},
                    {"name": "models/Veo-Preview-001"},
                    {"name": "models/imagen-3"},
                    {"name": "models/veo-alpha-test"},  # duplicate should be deduplicated
                ]
            },
        )

        models = list_veo_models(api_key="fake-test-key")
        self.assertEqual(models, ["veo-alpha-test", "Veo-Preview-001"])
        mock_get.assert_called_once()
        _, kwargs = mock_get.call_args
        self.assertEqual(kwargs.get("params"), {"key": "fake-test-key"})

    @mock.patch.dict(os.environ, {}, clear=True)
    @mock.patch("agents.video_gen.providers.veo.requests.get")
    @mock.patch("agents.video_gen.providers.veo.requests.post")
    def test_missing_api_key_fails_clearly(self, mock_post, mock_get):
        """Missing GEMINI_API_KEY raises a clear error before any HTTP request."""
        with mock.patch("core.settings.service.resolve_api_key", return_value=None):
            provider = VeoProvider()
            with self.assertRaises(ValueError) as ctx:
                provider.prepare(run_ctx={"run_dir": str(self.run_dir)}, character=self.character)

        self.assertIn("GEMINI_API_KEY is missing", str(ctx.exception))
        mock_get.assert_not_called()
        mock_post.assert_not_called()

    @mock.patch("agents.video_gen.providers.veo.requests.get")
    @mock.patch("agents.video_gen.providers.veo.requests.post")
    def test_rejects_model_not_in_live_model_list(self, mock_post, mock_get):
        """Configured veo_model not returned by list_veo_models() fails clearly."""
        mock_get.return_value = _make_response(
            200,
            json_data={"models": [{"name": "models/veo-live-1"}]},
        )

        with mock.patch.object(veo_module, "_resolve_gemini_api_key", return_value="fake-key"):
            provider = VeoProvider(veo_model="veo-nonexistent-99")
            with self.assertRaises(ValueError) as ctx:
                provider.prepare(
                    run_ctx={"run_dir": str(self.run_dir), "video_settings": {"veo_model": "veo-nonexistent-99"}},
                    character=self.character,
                )

        self.assertIn("veo-nonexistent-99", str(ctx.exception))
        self.assertIn("veo-live-1", str(ctx.exception))
        mock_post.assert_not_called()

    @mock.patch("agents.video_gen.providers.veo.requests.get")
    def test_empty_veo_model_list_raises_clear_error(self, mock_get):
        """If API returns zero Veo models, prepare() raises a clear error."""
        mock_get.return_value = _make_response(
            200,
            json_data={"models": [{"name": "models/gemini-2.5-flash"}]},
        )
        with mock.patch.object(veo_module, "_resolve_gemini_api_key", return_value="fake-key"):
            provider = VeoProvider()
            with self.assertRaises(RuntimeError) as ctx:
                provider.prepare(run_ctx={"run_dir": str(self.run_dir), "video_settings": {}}, character=self.character)

        self.assertIn("No Veo models", str(ctx.exception))

    @mock.patch("agents.video_gen.providers.veo.probe_video", return_value=(5.2, 1080, 1920))
    @mock.patch("agents.video_gen.providers.veo.time.sleep", return_value=None)
    @mock.patch("agents.video_gen.providers.veo.requests.post")
    @mock.patch("agents.video_gen.providers.veo.requests.get")
    def test_generate_success_path(self, mock_get, mock_post, mock_sleep, mock_probe):
        """Full Veo path: model probe -> LRO start -> poll pending -> poll done -> download -> probe."""
        secret_key = "test-secret-gemini-key-xyz"
        fake_mp4 = b"\x00\x00\x00\x18ftypmp42FAKEVIDEO"

        mock_get.side_effect = [
            # 1. list_veo_models
            _make_response(200, json_data={"models": [{"name": "models/veo-live-test"}]}),
            # 2. poll #1: not done
            _make_response(200, json_data={"name": "operations/op-123", "done": False}),
            # 3. poll #2: done with URI on Google API host
            _make_response(
                200,
                json_data={
                    "name": "operations/op-123",
                    "done": True,
                    "response": {
                        "generateVideoResponse": {
                            "generatedSamples": [
                                {"video": {"uri": "https://generativelanguage.googleapis.com/v1beta/files/vid123:download?alt=media"}}
                            ]
                        }
                    },
                },
            ),
            # 4. download video bytes
            _make_response(200, content=fake_mp4),
        ]
        mock_post.return_value = _make_response(200, json_data={"name": "operations/op-123"})

        with mock.patch.object(veo_module, "_resolve_gemini_api_key", return_value=secret_key):
            provider = VeoProvider(poll_interval_s=0.01, poll_timeout_s=30.0)
            provider.prepare(
                run_ctx={"run_dir": str(self.run_dir), "video_settings": {"veo_model": ""}},
                character=self.character,
            )
            self.assertEqual(provider.resolved_model, "veo-live-test")

            out_mp4 = self.agent_dir / "clips" / "scene_1.mp4"
            clip = provider.generate(
                scene={"id": "s1", "visual_prompt": "Neon city skyline", "duration_hint_s": 6.0},
                character=self.character,
                out_path=out_mp4,
            )

        self.assertEqual(clip.scene_id, "s1")
        self.assertEqual(clip.provider, "veo")
        self.assertEqual(clip.duration_s, 5.2)
        self.assertEqual(clip.width, 1080)
        self.assertEqual(clip.height, 1920)
        self.assertTrue(out_mp4.is_file())
        self.assertEqual(out_mp4.read_bytes(), fake_mp4)
        self.assertEqual(provider.clips_generated, 1)
        self.assertAlmostEqual(provider.estimated_cost_usd, 0.75)

        # Verify POST targeted the probed model with 9:16 aspectRatio
        post_url = mock_post.call_args[0][0]
        self.assertIn("models/veo-live-test:predictLongRunning", post_url)
        post_json = mock_post.call_args[1]["json"]
        self.assertEqual(post_json["parameters"]["aspectRatio"], "9:16")
        self.assertEqual(post_json["parameters"]["durationSeconds"], 6)

        # Verify download appended key for unsigned Google API host
        download_url = mock_get.call_args_list[3][0][0]
        self.assertIn("key=" + secret_key, download_url)
        self.assertIn("alt=media", download_url)

        mock_probe.assert_called_once_with(out_mp4)
        mock_sleep.assert_called_once()

    @mock.patch("agents.video_gen.providers.veo.time.sleep", return_value=None)
    @mock.patch("agents.video_gen.providers.veo.time.monotonic")
    @mock.patch("agents.video_gen.providers.veo.requests.post")
    @mock.patch("agents.video_gen.providers.veo.requests.get")
    def test_poll_timeout_raises_timeout_error(self, mock_get, mock_post, mock_monotonic, mock_sleep):
        """Polling past poll_timeout_s raises TimeoutError."""
        mock_monotonic.side_effect = [0.0, 5.0, 15.0]
        mock_get.side_effect = [
            _make_response(200, json_data={"models": [{"name": "models/veo-live-test"}]}),
            _make_response(200, json_data={"name": "operations/op-slow", "done": False}),
            _make_response(200, json_data={"name": "operations/op-slow", "done": False}),
        ]
        mock_post.return_value = _make_response(200, json_data={"name": "operations/op-slow"})

        with mock.patch.object(veo_module, "_resolve_gemini_api_key", return_value="fake-key"):
            provider = VeoProvider(poll_interval_s=1.0, poll_timeout_s=10.0)
            provider.prepare(run_ctx={"run_dir": str(self.run_dir), "video_settings": {}}, character=self.character)

            with self.assertRaises(TimeoutError) as ctx:
                provider.generate(
                    scene={"id": 1, "visual_prompt": "Slow clip"},
                    character=self.character,
                    out_path=self.agent_dir / "clips" / "scene_1.mp4",
                )

        self.assertIn("timed out", str(ctx.exception).lower())

    @mock.patch("agents.video_gen.providers.veo.requests.post")
    @mock.patch("agents.video_gen.providers.veo.requests.get")
    def test_cost_cap_refusal_max_clips_and_usd_make_zero_posts(self, mock_get, mock_post):
        """Cost guard refuses both max_clips exceeded and cost_cap_usd exceeded before any HTTP POST."""
        # Direct helper checks
        with self.assertRaises(ValueError) as ctx1:
            check_veo_cost_cap(clip_count=6, max_clips=5, cost_cap_usd=100.0, cost_per_clip_usd=0.75)
        self.assertIn("max_clips", str(ctx1.exception))

        with self.assertRaises(ValueError) as ctx2:
            check_veo_cost_cap(clip_count=4, max_clips=10, cost_cap_usd=2.0, cost_per_clip_usd=0.75)
        self.assertIn("cost_cap_usd", str(ctx2.exception))

        # Provider prepare refuses before calling GET /models or POST
        with mock.patch.object(veo_module, "_resolve_gemini_api_key", return_value="fake-key"):
            provider_clips = VeoProvider(max_clips=2, cost_cap_usd=50.0, cost_per_clip_usd=0.75)
            with self.assertRaises(ValueError):
                provider_clips.prepare(
                    run_ctx={"run_dir": str(self.run_dir), "planned_clips": 3, "video_settings": {}},
                    character=self.character,
                )

            provider_usd = VeoProvider(max_clips=10, cost_cap_usd=1.0, cost_per_clip_usd=0.75)
            with self.assertRaises(ValueError):
                provider_usd.prepare(
                    run_ctx={"run_dir": str(self.run_dir), "planned_clips": 2, "video_settings": {}},
                    character=self.character,
                )

        mock_get.assert_not_called()
        mock_post.assert_not_called()

    @mock.patch("agents.video_gen.providers.veo.requests.get")
    def test_download_does_not_append_key_for_non_google_or_signed_url(self, mock_get):
        """Download skips appending key for already-signed URLs and non-Google hosts."""
        mock_get.return_value = _make_response(200, content=b"bytes")
        provider = VeoProvider()
        provider.api_key = "super-secret"

        signed_url = "https://generativelanguage.googleapis.com/v1beta/files/x?signature=abc"
        provider._download_clip(signed_url, self.agent_dir / "a.mp4")
        self.assertEqual(mock_get.call_args_list[0][0][0], signed_url)

        cdn_url = "https://cdn.example.com/video.mp4"
        provider._download_clip(cdn_url, self.agent_dir / "b.mp4")
        self.assertEqual(mock_get.call_args_list[1][0][0], cdn_url)


if __name__ == "__main__":
    unittest.main()
