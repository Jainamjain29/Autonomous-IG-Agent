"""Unit tests for GoogleVideoProvider (Gemini Omni Interactions API) using mocked requests."""
from __future__ import annotations

import base64
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import requests

repo_root = str(Path(__file__).resolve().parents[3])
if repo_root not in sys.path:
    sys.path.insert(0, repo_root)

from agents.video_gen.defaults import (
    DEFAULT_GOOGLE_VIDEO_COST_CAP_USD,
    DEFAULT_GOOGLE_VIDEO_COST_PER_SECOND_USD,
    DEFAULT_GOOGLE_VIDEO_MAX_CLIPS,
    DEFAULT_GOOGLE_VIDEO_MODEL,
    DEFAULT_GOOGLE_VIDEO_RESOLUTION,
    ENGINE_RETRIES,
    GOOGLE_VIDEO_REQUEST_TIMEOUT_S,
    clamp_scene_duration_s,
)
from agents.video_gen.providers import google_video as gv_module
from agents.video_gen.providers.base import CharacterModel
from agents.video_gen.providers.google_video import (
    GEMINI_API_BASE,
    GoogleVideoProvider,
    check_google_video_cost_cap,
    list_google_video_models,
)


def _make_response(status_code: int = 200, json_data=None, content: bytes = b"", text: str = ""):
    resp = mock.MagicMock()
    resp.status_code = status_code
    resp.json.return_value = json_data if json_data is not None else {}
    resp.content = content
    resp.text = text
    return resp


class TestClampSceneDuration(unittest.TestCase):
    def test_rounds_up_and_clamps_to_3_10_default_5(self):
        self.assertEqual(clamp_scene_duration_s(None), 5)
        self.assertEqual(clamp_scene_duration_s(""), 5)
        self.assertEqual(clamp_scene_duration_s("bad"), 5)
        self.assertEqual(clamp_scene_duration_s(True), 5)
        self.assertEqual(clamp_scene_duration_s(0), 5)
        self.assertEqual(clamp_scene_duration_s(-3.5), 5)
        self.assertEqual(clamp_scene_duration_s(float("nan")), 5)
        self.assertEqual(clamp_scene_duration_s(float("inf")), 5)

        self.assertEqual(clamp_scene_duration_s(0.5), 3)
        self.assertEqual(clamp_scene_duration_s(2.1), 3)
        self.assertEqual(clamp_scene_duration_s(3.0), 3)
        self.assertEqual(clamp_scene_duration_s(3.1), 4)
        self.assertEqual(clamp_scene_duration_s(5.0), 5)
        self.assertEqual(clamp_scene_duration_s(5.01), 6)
        self.assertEqual(clamp_scene_duration_s(9.9), 10)
        self.assertEqual(clamp_scene_duration_s(10.0), 10)
        self.assertEqual(clamp_scene_duration_s(15.0), 10)


class TestGoogleVideoProvider(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.run_dir = Path(self.tmp_dir.name)
        self.agent_dir = self.run_dir / "video_gen"
        self.agent_dir.mkdir(parents=True, exist_ok=True)
        self.character = CharacterModel.build(description="Minimalist tech guide")

    def tearDown(self):
        self.tmp_dir.cleanup()

    def test_defaults_and_retry_budget(self):
        self.assertEqual(DEFAULT_GOOGLE_VIDEO_MODEL, "gemini-omni-1.2-flash")
        self.assertEqual(DEFAULT_GOOGLE_VIDEO_RESOLUTION, "720p")
        self.assertAlmostEqual(DEFAULT_GOOGLE_VIDEO_COST_PER_SECOND_USD, 0.07)
        self.assertEqual(DEFAULT_GOOGLE_VIDEO_MAX_CLIPS, 8)
        self.assertAlmostEqual(DEFAULT_GOOGLE_VIDEO_COST_CAP_USD, 5.0)
        self.assertEqual(GOOGLE_VIDEO_REQUEST_TIMEOUT_S, 600)
        self.assertEqual(GoogleVideoProvider().request_timeout_s, 600.0)
        self.assertEqual(ENGINE_RETRIES["google_video"], 0)

    @mock.patch("agents.video_gen.providers.google_video.requests.get")
    def test_list_models_paginates_uses_header_and_filters_omni(self, mock_get):
        """list_google_video_models follows nextPageToken, sends x-goog-api-key header, never in URL."""
        secret = "test-secret-header-key"
        mock_get.side_effect = [
            _make_response(
                200,
                json_data={
                    "models": [
                        {"name": "models/gemini-2.5-flash"},
                        {"name": "models/gemini-omni-1.2-flash"},
                        {"name": "models/imagen-3"},
                    ],
                    "nextPageToken": "page-2",
                },
            ),
            _make_response(
                200,
                json_data={
                    "models": [
                        {"name": "models/Gemini-Omni-Pro-Preview"},
                        {"name": "models/gemini-omni-1.2-flash"},  # duplicate
                    ]
                },
            ),
        ]

        models = list_google_video_models(api_key=secret)
        self.assertEqual(models, ["gemini-omni-1.2-flash", "Gemini-Omni-Pro-Preview"])
        self.assertEqual(mock_get.call_count, 2)

        for call in mock_get.call_args_list:
            url = call[0][0]
            headers = call[1].get("headers") or {}
            params = call[1].get("params") or {}
            self.assertNotIn(secret, url)
            self.assertNotIn("key", params)
            self.assertEqual(headers.get("x-goog-api-key"), secret)

        self.assertEqual(mock_get.call_args_list[1][1].get("params"), {"pageToken": "page-2"})

    @mock.patch.dict(os.environ, {}, clear=True)
    @mock.patch("agents.video_gen.providers.google_video.requests.get")
    @mock.patch("agents.video_gen.providers.google_video.requests.post")
    def test_missing_api_key_fails_clearly(self, mock_post, mock_get):
        with mock.patch("core.settings.service.resolve_api_key", return_value=None):
            provider = GoogleVideoProvider()
            with self.assertRaises(ValueError) as ctx:
                provider.prepare(run_ctx={"run_dir": str(self.run_dir)}, character=self.character)

        self.assertIn("GEMINI_API_KEY is missing", str(ctx.exception))
        mock_get.assert_not_called()
        mock_post.assert_not_called()

    @mock.patch("agents.video_gen.providers.google_video.requests.get")
    @mock.patch("agents.video_gen.providers.google_video.requests.post")
    def test_rejects_missing_or_empty_model_against_live_list(self, mock_post, mock_get):
        mock_get.return_value = _make_response(
            200,
            json_data={"models": [{"name": "models/gemini-omni-1.2-flash"}]},
        )

        with mock.patch.object(gv_module, "_resolve_gemini_api_key", return_value="fake-key"):
            provider = GoogleVideoProvider(google_video_model="gemini-omni-nonexistent")
            with self.assertRaises(ValueError) as ctx:
                provider.prepare(run_ctx={"run_dir": str(self.run_dir)}, character=self.character)
            self.assertIn("gemini-omni-nonexistent", str(ctx.exception))
            self.assertIn("gemini-omni-1.2-flash", str(ctx.exception))

            provider_empty = GoogleVideoProvider(google_video_model="")
            with self.assertRaises(ValueError) as ctx_empty:
                provider_empty.prepare(run_ctx={"run_dir": str(self.run_dir)}, character=self.character)
            self.assertIn("gemini-omni-1.2-flash", str(ctx_empty.exception))

        mock_post.assert_not_called()

    @mock.patch("agents.video_gen.providers.google_video.requests.get")
    def test_empty_live_omni_model_list_raises_clear_error(self, mock_get):
        mock_get.return_value = _make_response(
            200,
            json_data={"models": [{"name": "models/gemini-2.5-flash"}]},
        )
        with mock.patch.object(gv_module, "_resolve_gemini_api_key", return_value="fake-key"):
            provider = GoogleVideoProvider()
            with self.assertRaises(RuntimeError) as ctx:
                provider.prepare(run_ctx={"run_dir": str(self.run_dir)}, character=self.character)
        self.assertIn("No Gemini Omni video models", str(ctx.exception))

    @mock.patch("agents.video_gen.providers.google_video.probe_video", return_value=(6.0, 1080, 1920))
    @mock.patch("agents.video_gen.providers.google_video.time.sleep", return_value=None)
    @mock.patch("agents.video_gen.providers.google_video.requests.post")
    @mock.patch("agents.video_gen.providers.google_video.requests.get")
    def test_generate_uri_delivery_string_and_dict_state(self, mock_get, mock_post, mock_sleep, mock_probe):
        """URI delivery: POST /interactions -> poll file (string PROCESSING then ACTIVE) -> download -> probe."""
        secret = "test-secret-gemini-key-xyz"
        fake_mp4 = b"\x00\x00\x00\x18ftypmp42OMNI_URI"

        mock_get.side_effect = [
            # 1. list_google_video_models
            _make_response(200, json_data={"models": [{"name": "models/gemini-omni-1.2-flash"}]}),
            # 2. poll file #1 (dict state PROCESSING)
            _make_response(200, json_data={"name": "files/FILE123", "state": {"name": "PROCESSING"}}),
            # 3. poll file #2 (string state ACTIVE)
            _make_response(200, json_data={"name": "files/FILE123", "state": "ACTIVE"}),
            # 4. download bytes
            _make_response(200, content=fake_mp4),
            # 5. second clip poll (dict state ACTIVE)
            _make_response(200, json_data={"name": "files/FILE456", "state": {"name": "ACTIVE"}}),
            # 6. second clip download
            _make_response(200, content=fake_mp4),
        ]
        mock_post.side_effect = [
            _make_response(
                200,
                json_data={
                    "steps": [
                        {"type": "model_thought", "content": []},
                        {
                            "type": "model_output",
                            "content": [
                                {
                                    "type": "video",
                                    "uri": f"{GEMINI_API_BASE}/files/FILE123:download?alt=media",
                                }
                            ],
                        },
                    ]
                },
            ),
            _make_response(
                200,
                json_data={
                    "steps": [
                        {
                            "type": "model_output",
                            "content": [
                                {
                                    "type": "video",
                                    "uri": f"{GEMINI_API_BASE}/files/FILE456",
                                }
                            ],
                        }
                    ]
                },
            ),
        ]

        with mock.patch.object(gv_module, "_resolve_gemini_api_key", return_value=secret):
            provider = GoogleVideoProvider(
                google_video_model="gemini-omni-1.2-flash",
                resolution="720p",
                cost_per_second_usd=0.10,
                poll_interval_s=0.01,
                poll_timeout_s=30.0,
            )
            provider.prepare(run_ctx={"run_dir": str(self.run_dir)}, character=self.character)

            out1 = self.agent_dir / "clips" / "scene_s1.mp4"
            clip1 = provider.generate(
                scene={"id": "s1", "visual_prompt": "Neon city skyline", "duration_hint_s": 5.2},
                character=self.character,
                out_path=out1,
            )
            out2 = self.agent_dir / "clips" / "scene_s2.mp4"
            clip2 = provider.generate(
                scene={"id": "s2", "visual_prompt": "Robot waving", "duration_hint_s": 2.0},
                character=self.character,
                out_path=out2,
            )

        self.assertEqual(clip1.provider, "google_video")
        self.assertEqual(clip1.scene_id, "s1")
        self.assertEqual(out1.read_bytes(), fake_mp4)
        self.assertEqual(out2.read_bytes(), fake_mp4)
        self.assertEqual(provider.accepted_requests, 2)
        self.assertEqual(provider.clips_generated, 2)
        # s1: ceil(5.2) = 6s ($0.60), s2: max(3, ceil(2.0)) = 3s ($0.30) => $0.90
        self.assertAlmostEqual(provider.estimated_cost_usd, 0.90)

        # Verify POST URL, header auth (never in URL), and exact request payload shape
        post_url = mock_post.call_args_list[0][0][0]
        self.assertEqual(post_url, f"{GEMINI_API_BASE}/interactions")
        self.assertNotIn(secret, post_url)
        self.assertEqual(mock_post.call_args_list[0][1]["headers"]["x-goog-api-key"], secret)
        post_body = mock_post.call_args_list[0][1]["json"]
        self.assertEqual(post_body["model"], "gemini-omni-1.2-flash")
        self.assertEqual(
            post_body["response_format"],
            {
                "type": "video",
                "aspect_ratio": "9:16",
                "resolution": "720p",
                "duration": "6s",
                "delivery": "uri",
            },
        )
        self.assertFalse(post_body["background"])
        self.assertFalse(post_body["store"])
        self.assertFalse(post_body["stream"])

        # Verify file polling stripped :download?alt=media and used header auth
        poll_url = mock_get.call_args_list[1][0][0]
        self.assertEqual(poll_url, f"{GEMINI_API_BASE}/files/FILE123")
        self.assertNotIn(secret, poll_url)
        self.assertEqual(mock_get.call_args_list[1][1]["headers"]["x-goog-api-key"], secret)

        # Verify download #1 kept :download?alt=media and download #2 appended it
        dl1_url = mock_get.call_args_list[3][0][0]
        self.assertEqual(dl1_url, f"{GEMINI_API_BASE}/files/FILE123:download?alt=media")
        self.assertNotIn(secret, dl1_url)
        self.assertEqual(mock_get.call_args_list[3][1]["headers"]["x-goog-api-key"], secret)

        dl2_url = mock_get.call_args_list[5][0][0]
        self.assertEqual(dl2_url, f"{GEMINI_API_BASE}/files/FILE456:download?alt=media")
        self.assertNotIn(secret, dl2_url)
        self.assertEqual(mock_get.call_args_list[5][1]["headers"]["x-goog-api-key"], secret)

        self.assertEqual(mock_probe.call_count, 2)
        mock_sleep.assert_called_once()

    @mock.patch("agents.video_gen.providers.google_video.probe_video", return_value=(4.0, 1080, 1920))
    @mock.patch("agents.video_gen.providers.google_video.requests.post")
    @mock.patch("agents.video_gen.providers.google_video.requests.get")
    def test_generate_base64_data_delivery(self, mock_get, mock_post, mock_probe):
        raw_mp4 = b"\x00\x00\x00\x18ftypmp42INLINE"
        encoded = base64.b64encode(raw_mp4).decode("ascii")

        mock_get.return_value = _make_response(
            200,
            json_data={"models": [{"name": "models/gemini-omni-1.2-flash"}]},
        )
        mock_post.return_value = _make_response(
            200,
            json_data={
                "steps": [
                    {
                        "type": "model_output",
                        "content": [{"type": "video", "data": encoded}],
                    }
                ]
            },
        )

        with mock.patch.object(gv_module, "_resolve_gemini_api_key", return_value="fake-key"):
            provider = GoogleVideoProvider(cost_per_second_usd=0.10)
            provider.prepare(run_ctx={"run_dir": str(self.run_dir)}, character=self.character)

            out_mp4 = self.agent_dir / "clips" / "scene_inline.mp4"
            clip = provider.generate(
                scene={"id": 1, "visual_prompt": "Glow", "duration_hint_s": 4.0},
                character=self.character,
                out_path=out_mp4,
            )

        self.assertEqual(out_mp4.read_bytes(), raw_mp4)
        self.assertEqual(clip.duration_s, 4.0)
        self.assertEqual(mock_get.call_count, 1)  # Only model list, no file poll/download
        mock_probe.assert_called_once_with(out_mp4)

    @mock.patch("agents.video_gen.providers.google_video.requests.get")
    def test_download_never_sends_key_to_non_google_host(self, mock_get):
        mock_get.return_value = _make_response(200, content=b"cdn-bytes")
        provider = GoogleVideoProvider()
        provider.api_key = "super-secret-api-key"

        cdn_url = "https://cdn.example.com/generated/clip.mp4"
        dest = self.agent_dir / "cdn.mp4"
        provider._download_clip(cdn_url, dest)

        self.assertEqual(dest.read_bytes(), b"cdn-bytes")
        called_url = mock_get.call_args[0][0]
        called_headers = mock_get.call_args[1].get("headers")
        self.assertEqual(called_url, cdn_url)
        self.assertNotIn("super-secret-api-key", called_url)
        self.assertIsNone(called_headers)

    @mock.patch("agents.video_gen.providers.google_video.requests.post")
    @mock.patch("agents.video_gen.providers.google_video.requests.get")
    def test_accepted_failed_request_counts_toward_running_cap(self, mock_get, mock_post):
        """HTTP 2xx followed by file FAILED still counts toward cap and blocks subsequent scene."""
        mock_get.side_effect = [
            _make_response(200, json_data={"models": [{"name": "models/gemini-omni-1.2-flash"}]}),
            _make_response(
                200,
                json_data={"name": "files/BAD1", "state": "FAILED", "error": {"message": "bad encode"}},
            ),
        ]
        mock_post.return_value = _make_response(
            200,
            json_data={
                "steps": [
                    {
                        "type": "model_output",
                        "content": [{"type": "video", "uri": f"{GEMINI_API_BASE}/files/BAD1"}],
                    }
                ]
            },
        )

        with mock.patch.object(gv_module, "_resolve_gemini_api_key", return_value="fake-key"):
            provider = GoogleVideoProvider(
                cost_per_second_usd=0.10,
                cost_cap_usd=0.80,
                max_clips=5,
                poll_interval_s=0.01,
            )
            provider.prepare(run_ctx={"run_dir": str(self.run_dir)}, character=self.character)

            # Scene 1: 5s ($0.50) accepted, then file processing FAILS
            with self.assertRaises(RuntimeError) as ctx1:
                provider.generate(
                    scene={"id": 1, "visual_prompt": "First", "duration_hint_s": 5.0},
                    character=self.character,
                    out_path=self.agent_dir / "s1.mp4",
                )
            self.assertIn("FAILED", str(ctx1.exception))
            self.assertEqual(provider.accepted_requests, 1)
            self.assertAlmostEqual(provider.estimated_cost_usd, 0.50)
            self.assertEqual(provider.clips_generated, 0)

            # Scene 2: 5s ($0.50) would push total to $1.00 > $0.80 cap -> refused before POST!
            with self.assertRaises(ValueError) as ctx2:
                provider.generate(
                    scene={"id": 2, "visual_prompt": "Second", "duration_hint_s": 5.0},
                    character=self.character,
                    out_path=self.agent_dir / "s2.mp4",
                )
            self.assertIn("google_video_cost_cap_usd", str(ctx2.exception))
            self.assertEqual(mock_post.call_count, 1)

    @mock.patch("agents.video_gen.providers.google_video.time.sleep", return_value=None)
    @mock.patch("agents.video_gen.providers.google_video.time.monotonic")
    @mock.patch("agents.video_gen.providers.google_video.requests.post")
    @mock.patch("agents.video_gen.providers.google_video.requests.get")
    def test_poll_timeout_raises_timeout_error(self, mock_get, mock_post, mock_monotonic, mock_sleep):
        mock_monotonic.side_effect = [0.0, 5.0, 15.0]
        mock_get.side_effect = [
            _make_response(200, json_data={"models": [{"name": "models/gemini-omni-1.2-flash"}]}),
            _make_response(200, json_data={"name": "files/SLOW1", "state": "PROCESSING"}),
            _make_response(200, json_data={"name": "files/SLOW1", "state": "PROCESSING"}),
        ]
        mock_post.return_value = _make_response(
            200,
            json_data={
                "steps": [
                    {
                        "type": "model_output",
                        "content": [{"type": "video", "uri": f"{GEMINI_API_BASE}/files/SLOW1"}],
                    }
                ]
            },
        )

        with mock.patch.object(gv_module, "_resolve_gemini_api_key", return_value="fake-key"):
            provider = GoogleVideoProvider(poll_interval_s=1.0, poll_timeout_s=10.0)
            provider.prepare(run_ctx={"run_dir": str(self.run_dir)}, character=self.character)

            with self.assertRaises(TimeoutError) as ctx:
                provider.generate(
                    scene={"id": 1, "visual_prompt": "Slow"},
                    character=self.character,
                    out_path=self.agent_dir / "slow.mp4",
                )
        self.assertIn("ACTIVE", str(ctx.exception))

    @mock.patch("agents.video_gen.providers.google_video.requests.post")
    @mock.patch("agents.video_gen.providers.google_video.requests.get")
    def test_preflight_cost_guard_refuses_before_any_http(self, mock_get, mock_post):
        with self.assertRaises(ValueError) as ctx_clips:
            check_google_video_cost_cap([5, 5, 5], max_clips=2, cost_cap_usd=100.0, cost_per_second_usd=0.10)
        self.assertIn("google_video_max_clips", str(ctx_clips.exception))

        with self.assertRaises(ValueError) as ctx_cost:
            check_google_video_cost_cap([5, 6], max_clips=10, cost_cap_usd=1.0, cost_per_second_usd=0.10)
        self.assertIn("google_video_cost_cap_usd", str(ctx_cost.exception))

        # Exact boundary succeeds
        self.assertAlmostEqual(
            check_google_video_cost_cap([3, 5, 2], max_clips=3, cost_cap_usd=1.10, cost_per_second_usd=0.10),
            1.10,
        )

        with mock.patch.object(gv_module, "_resolve_gemini_api_key", return_value="fake-key"):
            p = GoogleVideoProvider(max_clips=2, cost_cap_usd=1.0, cost_per_second_usd=0.10)
            with self.assertRaises(ValueError):
                p.prepare(
                    run_ctx={"run_dir": str(self.run_dir), "planned_durations": [6, 6]},
                    character=self.character,
                )
        mock_get.assert_not_called()
        mock_post.assert_not_called()

    @mock.patch("agents.video_gen.providers.google_video.probe_video", return_value=(5.0, 1080, 1920))
    @mock.patch("agents.video_gen.providers.google_video.time.sleep", return_value=None)
    @mock.patch("agents.video_gen.providers.google_video.requests.post")
    @mock.patch("agents.video_gen.providers.google_video.requests.get")
    def test_retry_policy_429_5xx_once_and_never_timeout(self, mock_get, mock_post, mock_sleep, mock_probe):
        secret = "secret-retry-key"
        encoded = base64.b64encode(b"ok-mp4").decode("ascii")
        mock_get.return_value = _make_response(
            200,
            json_data={"models": [{"name": "models/gemini-omni-1.2-flash"}]},
        )

        with mock.patch.object(gv_module, "_resolve_gemini_api_key", return_value=secret):
            provider = GoogleVideoProvider(retry_backoff_s=0.0, cost_per_second_usd=0.10, cost_cap_usd=5.0)
            provider.prepare(run_ctx={"run_dir": str(self.run_dir)}, character=self.character)

            # 1. HTTP 429 retries once and succeeds; counts as 1 accepted request
            mock_post.side_effect = [
                _make_response(429, text="rate limited"),
                _make_response(
                    200,
                    json_data={"steps": [{"type": "model_output", "content": [{"type": "video", "data": encoded}]}]},
                ),
            ]
            provider.generate({"id": 1, "visual_prompt": "A", "duration_hint_s": 5}, self.character, self.agent_dir / "1.mp4")
            self.assertEqual(mock_post.call_count, 2)
            self.assertEqual(provider.accepted_requests, 1)

            # 2. HTTP 503 retries AT MOST ONCE (2 calls total) then fails
            mock_post.reset_mock()
            mock_post.side_effect = [
                _make_response(503, text=f"unavailable {secret}"),
                _make_response(503, text=f"still unavailable {secret}"),
            ]
            with self.assertRaises(RuntimeError) as ctx_503:
                provider.generate({"id": 2, "visual_prompt": "B", "duration_hint_s": 5}, self.character, self.agent_dir / "2.mp4")
            self.assertEqual(mock_post.call_count, 2)
            self.assertNotIn(secret, str(ctx_503.exception))
            self.assertIn("***REDACTED***", str(ctx_503.exception))

            # 3. HTTP 400 does NOT retry (1 call total)
            mock_post.reset_mock()
            mock_post.side_effect = [_make_response(400, text="bad request")]
            with self.assertRaises(RuntimeError):
                provider.generate({"id": 3, "visual_prompt": "C", "duration_hint_s": 5}, self.character, self.agent_dir / "3.mp4")
            self.assertEqual(mock_post.call_count, 1)

            # 4. requests.ReadTimeout / requests.Timeout NEVER retries (1 call total)
            mock_post.reset_mock()
            mock_post.side_effect = [requests.ReadTimeout(f"read timeout with {secret}")]
            with self.assertRaises(TimeoutError) as ctx_to:
                provider.generate({"id": 4, "visual_prompt": "D", "duration_hint_s": 5}, self.character, self.agent_dir / "4.mp4")
            self.assertEqual(mock_post.call_count, 1)
            self.assertNotIn(secret, str(ctx_to.exception))

    @mock.patch("agents.video_gen.providers.google_video.probe_video", return_value=(5.0, 1080, 1920))
    @mock.patch("agents.video_gen.providers.google_video.requests.post")
    @mock.patch("agents.video_gen.providers.google_video.requests.get")
    def test_post_interaction_uses_600s_timeout_by_default(self, mock_get, mock_post, mock_probe):
        encoded = base64.b64encode(b"ok-mp4").decode("ascii")
        mock_get.return_value = _make_response(
            200,
            json_data={"models": [{"name": "models/gemini-omni-1.2-flash"}]},
        )
        mock_post.return_value = _make_response(
            200,
            json_data={"steps": [{"type": "model_output", "content": [{"type": "video", "data": encoded}]}]},
        )
        with mock.patch.object(gv_module, "_resolve_gemini_api_key", return_value="fake-key"):
            provider = GoogleVideoProvider()
            provider.prepare(run_ctx={"run_dir": str(self.run_dir)}, character=self.character)
            provider.generate({"id": 1, "visual_prompt": "A", "duration_hint_s": 5}, self.character, self.agent_dir / "1.mp4")
        self.assertEqual(mock_post.call_args[1]["timeout"], 600)

    @mock.patch("agents.video_gen.providers.google_video.requests.post")
    @mock.patch("agents.video_gen.providers.google_video.requests.get")
    def test_timeout_and_connection_error_count_toward_spend_and_persist(self, mock_get, mock_post):
        secret = "secret-billing-key"
        mock_get.return_value = _make_response(
            200,
            json_data={"models": [{"name": "models/gemini-omni-1.2-flash"}]},
        )
        spend_path = self.agent_dir / "spend.json"
        with mock.patch.object(gv_module, "_resolve_gemini_api_key", return_value=secret):
            provider = GoogleVideoProvider(
                cost_per_second_usd=0.07,
                cost_cap_usd=0.80,
                max_clips=5,
                retry_backoff_s=0.0,
            )
            provider.prepare(run_ctx={"run_dir": str(self.run_dir)}, character=self.character)

            # Scene 1: 5s ($0.35) ReadTimeout -> NOT retried, counted & persisted
            mock_post.side_effect = [requests.ReadTimeout(f"timeout {secret}")]
            with self.assertRaises(TimeoutError):
                provider.generate(
                    {"id": "s1", "visual_prompt": "Timeout scene", "duration_hint_s": 5},
                    self.character,
                    self.agent_dir / "s1.mp4",
                )
            self.assertEqual(mock_post.call_count, 1)
            self.assertEqual(provider.accepted_or_attempted_requests, 1)
            self.assertEqual(provider.accepted_requests, 0)
            self.assertAlmostEqual(provider.spent_usd, 0.35)
            self.assertAlmostEqual(provider.estimated_cost_usd, 0.35)
            self.assertTrue(spend_path.is_file())
            ledger1 = json.loads(spend_path.read_text(encoding="utf-8"))
            self.assertEqual(ledger1["engine"], "google_video")
            self.assertAlmostEqual(ledger1["spent_usd"], 0.35)
            self.assertEqual(len(ledger1["requests"]), 1)
            self.assertEqual(ledger1["requests"][0]["status"], "timeout")
            self.assertNotIn(secret, json.dumps(ledger1))
            self.assertIn("updated_at", ledger1)

            # Scene 2: 5s ($0.35) ConnectionError -> NOT retried, counted & persisted (total $0.70)
            mock_post.reset_mock()
            mock_post.side_effect = [requests.ConnectionError(f"dropped {secret}")]
            with self.assertRaises(RuntimeError):
                provider.generate(
                    {"id": "s2", "visual_prompt": "Dropped scene", "duration_hint_s": 5},
                    self.character,
                    self.agent_dir / "s2.mp4",
                )
            self.assertEqual(mock_post.call_count, 1)
            self.assertEqual(provider.accepted_or_attempted_requests, 2)
            self.assertAlmostEqual(provider.spent_usd, 0.70)
            ledger2 = json.loads(spend_path.read_text(encoding="utf-8"))
            self.assertAlmostEqual(ledger2["spent_usd"], 0.70)
            self.assertEqual(len(ledger2["requests"]), 2)
            self.assertEqual(ledger2["requests"][1]["status"], "connection_error")
            self.assertNotIn(secret, json.dumps(ledger2))

            # Scene 3: 3s ($0.21) would push $0.70 + $0.21 = $0.91 > $0.80 cap -> refused BEFORE POST
            mock_post.reset_mock()
            with self.assertRaises(ValueError) as ctx_cap:
                provider.generate(
                    {"id": "s3", "visual_prompt": "Blocked", "duration_hint_s": 3},
                    self.character,
                    self.agent_dir / "s3.mp4",
                )
            self.assertIn("google_video_cost_cap_usd", str(ctx_cap.exception))
            mock_post.assert_not_called()

    @mock.patch("agents.video_gen.providers.google_video.requests.post")
    @mock.patch("agents.video_gen.providers.google_video.requests.get")
    def test_failed_after_accept_persists_status_without_double_counting(self, mock_get, mock_post):
        mock_get.side_effect = [
            _make_response(200, json_data={"models": [{"name": "models/gemini-omni-1.2-flash"}]}),
            _make_response(200, json_data={"name": "files/BAD2", "state": "FAILED"}),
        ]
        mock_post.return_value = _make_response(
            200,
            json_data={
                "steps": [
                    {
                        "type": "model_output",
                        "content": [{"type": "video", "uri": f"{GEMINI_API_BASE}/files/BAD2"}],
                    }
                ]
            },
        )
        with mock.patch.object(gv_module, "_resolve_gemini_api_key", return_value="fake-key"):
            provider = GoogleVideoProvider(cost_per_second_usd=0.07, poll_interval_s=0.01)
            provider.prepare(run_ctx={"run_dir": str(self.run_dir)}, character=self.character)
            with self.assertRaises(RuntimeError):
                provider.generate(
                    {"id": 1, "visual_prompt": "Bad", "duration_hint_s": 5},
                    self.character,
                    self.agent_dir / "bad.mp4",
                )
        ledger = json.loads((self.agent_dir / "spend.json").read_text(encoding="utf-8"))
        self.assertEqual(len(ledger["requests"]), 1)
        self.assertEqual(ledger["requests"][0]["status"], "failed_after_accept")
        self.assertAlmostEqual(ledger["spent_usd"], 0.35)
        self.assertEqual(provider.accepted_requests, 1)
        self.assertEqual(provider.accepted_or_attempted_requests, 1)

    @mock.patch("agents.video_gen.providers.google_video.probe_video", return_value=(5.0, 1080, 1920))
    @mock.patch("agents.video_gen.providers.google_video.requests.post")
    @mock.patch("agents.video_gen.providers.google_video.requests.get")
    def test_character_image_input_schema(self, mock_get, mock_post, mock_probe):
        encoded_vid = base64.b64encode(b"ok-mp4").decode("ascii")
        mock_get.return_value = _make_response(
            200,
            json_data={"models": [{"name": "models/gemini-omni-1.2-flash"}]},
        )
        mock_post.return_value = _make_response(
            200,
            json_data={"steps": [{"type": "model_output", "content": [{"type": "video", "data": encoded_vid}]}]},
        )

        # Create PNG, JPEG, and unknown-ext reference image files
        png_bytes = b"\x89PNG\r\n\x1a\nfake-png"
        png_path = self.run_dir / "char.png"
        png_path.write_bytes(png_bytes)

        jpg_bytes = b"\xff\xd8\xff\xe0fake-jpg"
        jpg_path = self.run_dir / "char.jpg"
        jpg_path.write_bytes(jpg_bytes)

        raw_bytes = b"mystery-img"
        raw_path = self.run_dir / "char.unknownext"
        raw_path.write_bytes(raw_bytes)

        with mock.patch.object(gv_module, "_resolve_gemini_api_key", return_value="fake-key"):
            provider = GoogleVideoProvider()
            provider.prepare(run_ctx={"run_dir": str(self.run_dir)}, character=self.character)

            # 1. character with image_path attribute (PNG)
            char_attr = CharacterModel.build(description="Host")
            setattr(char_attr, "image_path", str(png_path))
            provider.generate({"id": 1, "visual_prompt": "Intro", "duration_hint_s": 5}, char_attr, self.agent_dir / "1.mp4")
            body1 = mock_post.call_args[1]["json"]
            self.assertIsInstance(body1["input"], list)
            self.assertEqual(len(body1["input"]), 2)
            self.assertEqual(body1["input"][0]["type"], "image")
            self.assertEqual(body1["input"][0]["mime_type"], "image/png")
            self.assertEqual(body1["input"][0]["data"], base64.b64encode(png_bytes).decode("ascii"))
            self.assertEqual(body1["input"][1]["type"], "text")
            self.assertIn("Scene: Intro", body1["input"][1]["text"])

            # 2. character with reference_image (JPEG MIME inference)
            char_jpg = CharacterModel.build(description="Host", reference_image=str(jpg_path))
            provider.generate({"id": 2, "visual_prompt": "Mid", "duration_hint_s": 5}, char_jpg, self.agent_dir / "2.mp4")
            body2 = mock_post.call_args[1]["json"]
            self.assertEqual(body2["input"][0]["mime_type"], "image/jpeg")
            self.assertEqual(body2["input"][0]["data"], base64.b64encode(jpg_bytes).decode("ascii"))

            # 3. Unknown extension falls back to image/png
            char_raw = CharacterModel.build(description="Host", reference_image=str(raw_path))
            provider.generate({"id": 3, "visual_prompt": "Fallback", "duration_hint_s": 5}, char_raw, self.agent_dir / "3.mp4")
            body3 = mock_post.call_args[1]["json"]
            self.assertEqual(body3["input"][0]["mime_type"], "image/png")

            # 4. No image -> plain string input (backwards compatible)
            provider.generate({"id": 4, "visual_prompt": "TextOnly", "duration_hint_s": 5}, self.character, self.agent_dir / "4.mp4")
            body4 = mock_post.call_args[1]["json"]
            self.assertIsInstance(body4["input"], str)
            self.assertIn("Scene: TextOnly", body4["input"])

    @mock.patch("agents.video_gen.providers.google_video.probe_video", return_value=(5.0, 1080, 1920))
    @mock.patch("agents.video_gen.providers.google_video.requests.post")
    @mock.patch("agents.video_gen.providers.google_video.requests.get")
    def test_max_clips_limits_plan_scenes_and_per_scene_cap_blocks_third_attempt(self, mock_get, mock_post, mock_probe):
        """A2: max_clips applies to plan scene count; repeat attempts bounded by dollar cap and max 2 per scene."""
        encoded_vid = base64.b64encode(b"ok-mp4").decode("ascii")
        mock_get.return_value = _make_response(
            200,
            json_data={"models": [{"name": "models/gemini-omni-1.2-flash"}]},
        )
        mock_post.return_value = _make_response(
            200,
            json_data={"steps": [{"type": "model_output", "content": [{"type": "video", "data": encoded_vid}]}]},
        )

        # 8-scene plan with 1 prior timeout on scene 1 MUST pass max_clips=8 on resume
        self.assertAlmostEqual(
            check_google_video_cost_cap(
                [5] * 8,
                max_clips=8,
                cost_cap_usd=10.0,
                cost_per_second_usd=0.07,
                already_spent_usd=0.35,
                already_used_clips=1,
                total_plan_scenes=8,
            ),
            round(0.35 + 40 * 0.07, 4),
        )
        # 9-scene plan MUST be refused by max_clips=8
        with self.assertRaises(ValueError) as ctx_plan:
            check_google_video_cost_cap(
                [5] * 9,
                max_clips=8,
                cost_cap_usd=100.0,
                cost_per_second_usd=0.07,
                total_plan_scenes=9,
            )
        self.assertIn("plan has 9 scenes", str(ctx_plan.exception))

        # Scene with 1 prior timeout succeeds on attempt 2 even at max_clips=8 with 8 scenes remaining
        spend_path = self.agent_dir / "spend.json"
        spend_path.write_text(
            json.dumps(
                {
                    "engine": "google_video",
                    "spent_usd": 0.35,
                    "requests": [
                        {
                            "scene_id": "s1",
                            "duration_s": 5,
                            "cost_usd": 0.35,
                            "status": "timeout",
                            "timestamp": "2026-12-23T10:00:00+00:00",
                        }
                    ],
                    "updated_at": "2026-12-23T10:00:00+00:00",
                }
            ),
            encoding="utf-8",
        )
        with mock.patch.object(gv_module, "_resolve_gemini_api_key", return_value="fake-key"):
            provider = GoogleVideoProvider(max_clips=8, cost_cap_usd=10.0, cost_per_second_usd=0.07)
            provider.prepare(
                run_ctx={
                    "run_dir": str(self.run_dir),
                    "planned_durations": [5] * 8,
                    "total_plan_scenes": 8,
                    "planned_scene_ids": [f"s{i}" for i in range(1, 9)],
                },
                character=self.character,
            )
            # Attempt 2 for s1 succeeds
            provider.generate({"id": "s1", "visual_prompt": "Retry", "duration_hint_s": 5}, self.character, self.agent_dir / "s1.mp4")
            self.assertEqual(mock_post.call_count, 1)
            self.assertEqual(provider.attempts_for_scene("s1"), 2)

            # Attempt 3 for s1 is refused BEFORE HTTP POST even though cost cap has plenty of room
            mock_post.reset_mock()
            with self.assertRaises(ValueError) as ctx_3rd:
                provider.generate({"id": "s1", "visual_prompt": "Third", "duration_hint_s": 5}, self.character, self.agent_dir / "s1_3.mp4")
            self.assertIn("max 2 attempts per scene", str(ctx_3rd.exception))
            mock_post.assert_not_called()

            # Pre-flight check_cost_guard also refuses scene with 2 attempts
            with self.assertRaises(ValueError) as ctx_pre:
                provider.check_cost_guard([5], total_plan_scenes=8, planned_scene_ids=["s1"])
            self.assertIn("max 2 attempts per scene", str(ctx_pre.exception))


if __name__ == "__main__":
    unittest.main()
