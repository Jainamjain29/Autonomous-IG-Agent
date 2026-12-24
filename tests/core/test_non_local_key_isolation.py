"""Guard tests ensuring non-local users never inherit owner env keys or global settings (PROMPT 4B)."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agents.content.agent import ContentAgent
from agents.posting.agent import PostingAgent
from agents.posting.platforms.instagram import InstagramAdapter
from agents.posting.platforms.youtube import YouTubeAdapter
from agents.qc.agent import QCAgent
from agents.qc.critic import run_advisory_critic
from agents.video_gen.agent import VideoGenAgent
from agents.video_gen.providers.base import CharacterModel
from agents.video_gen.providers.google_video import (
    GoogleVideoProvider,
    list_google_video_models,
)
from core.contracts import AgentTask, RunSpec
from core.llm.providers import _call_gemini_rest, _call_openai_compat_rest
from core.settings.service import save_video_settings
from core.settings.store import init_settings_db


OWNER_ENV_SECRETS = {
    "GEMINI_API_KEY": "AQ.OWNER_FAKE_GEMINI_KEY_1234567890",
    "OPENAI_API_KEY": "sk-OWNER_FAKE_OPENAI_KEY_1234567890",
    "ANTHROPIC_API_KEY": "sk-ant-OWNER_FAKE_ANTHROPIC_KEY_1234",
    "DEEPSEEK_API_KEY": "sk-OWNER_FAKE_DEEPSEEK_KEY_1234567",
    "GROQ_API_KEY": "gsk_OWNER_FAKE_GROQ_KEY_1234567890",
    "CUSTOM_API_KEY": "OWNER_FAKE_CUSTOM_KEY_1234567890",
    "META_ACCESS_TOKEN": "IGAA_OWNER_FAKE_META_TOKEN_12345678",
    "IG_USER_ID": "17841499999999",
    "NGROK_AUTHTOKEN": "OWNER_FAKE_NGROK_TOKEN_1234567890",
    "GOOGLE_CLIENT_ID": "OWNER_FAKE_GOOGLE_CLIENT_ID_12345",
    "GOOGLE_CLIENT_SECRET": "OWNER_FAKE_GOOGLE_CLIENT_SECRET_1",
    "YOUTUBE_CLIENT_ID": "OWNER_FAKE_YT_CLIENT_ID_123456789",
    "YOUTUBE_CLIENT_SECRET": "OWNER_FAKE_YT_CLIENT_SECRET_12345",
    "GOOGLE_APPLICATION_CREDENTIALS": "/tmp/owner_fake_creds.json",
    "LLM_PROVIDER": "openai_compat",
    "OPENAI_BASE_URL": "https://owner-proxy.invalid/v1",
}

SENSITIVE_VALUES = [
    v for k, v in OWNER_ENV_SECRETS.items()
    if k not in ("LLM_PROVIDER", "OPENAI_BASE_URL", "GOOGLE_APPLICATION_CREDENTIALS")
]


class TestNonLocalKeyIsolation(unittest.TestCase):
    """Run every agent and engine as user 'bob' with owner keys in env and assert zero leaks & zero HTTP."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.db_path = self.tmp_path / "core.db"
        self.run_dir = self.tmp_path / "run_bob"
        self.run_dir.mkdir(parents=True, exist_ok=True)
        init_settings_db(self.db_path)

        # Minimal valid run artifacts so agents proceed straight to settings/key resolution
        (self.run_dir / "content").mkdir(parents=True, exist_ok=True)
        (self.run_dir / "content" / "plan.json").write_text(
            json.dumps({
                "title": "Test Title",
                "topic": "Test Topic",
                "hook": "Test hook line",
                "script": "Short test narration.",
                "scenes": [
                    {
                        "id": 1,
                        "narration": "Short test narration.",
                        "visual_prompt": "Abstract neon geometry, vertical 9:16, no on-screen text.",
                        "duration_hint_s": 4.0,
                    }
                ],
                "caption": "Short test hook.\n#Test #Tech #AI",
                "hashtags": ["#Test", "#Tech", "#AI"],
                "platform_text": {
                    "instagram": {"caption": "Short test hook.\n#Test #Tech #AI"},
                    "youtube": {"title": "Test Title", "description": "Test desc"},
                },
            }),
            encoding="utf-8",
        )
        (self.run_dir / "sync_merge").mkdir(parents=True, exist_ok=True)
        self.video_path = self.run_dir / "sync_merge" / "final_video.mp4"
        self.video_path.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64)
        (self.run_dir / "sync_merge" / "output.json").write_text(
            json.dumps({"video_path": str(self.video_path), "duration_s": 4.0}),
            encoding="utf-8",
        )
        (self.run_dir / "qc").mkdir(parents=True, exist_ok=True)
        (self.run_dir / "qc" / "report.json").write_text(
            json.dumps({"passed": True, "checks": []}), encoding="utf-8"
        )
        (self.run_dir / "approval.json").write_text(
            json.dumps({"approved": True, "reviewer": "bob"}), encoding="utf-8"
        )

        self.http_calls = []

        def _forbid_http(*args, **kwargs):
            self.http_calls.append((args, kwargs))
            raise AssertionError(f"Unexpected HTTP call for non-local user bob: {args}")

        self._env_patch = mock.patch.dict(
            os.environ,
            {
                **OWNER_ENV_SECRETS,
                "CORE_DB_PATH": str(self.db_path),
                "SETTINGS_MASTER_KEY": "dGVzdC1tYXN0ZXIta2V5LTMyLWJ5dGVzLTEyMzQ1Njc=",
            },
            clear=False,
        )
        self._env_patch.start()
        self._patches = [
            mock.patch("requests.get", side_effect=_forbid_http),
            mock.patch("requests.post", side_effect=_forbid_http),
            mock.patch("requests.request", side_effect=_forbid_http),
            mock.patch("requests.Session.request", side_effect=_forbid_http),
            mock.patch("urllib.request.urlopen", side_effect=_forbid_http),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self) -> None:
        for p in reversed(self._patches):
            p.stop()
        self._env_patch.stop()
        self._tmp.cleanup()

    def _assert_no_owner_secrets(self, blob: str) -> None:
        for secret in SENSITIVE_VALUES:
            self.assertNotIn(secret, blob, f"Owner secret leaked into output/error/file: {secret[:8]}...")
        self.assertEqual(self.http_calls, [], f"Expected zero HTTP calls, got: {self.http_calls}")

    def _make_task(self, *, video_engine: str | None = None, platforms: list[str] | None = None) -> AgentTask:
        spec = RunSpec(
            mode="generate",
            topic="Isolated topic for bob",
            platforms=platforms or ["instagram", "youtube"],
            video_engine=video_engine,
            user_id="bob",
        )
        return AgentTask(
            run_id="run_bob_1",
            run_dir=str(self.run_dir),
            spec=spec,
            user_id="bob",
        )

    def test_google_video_provider_refuses_bob_before_http(self) -> None:
        with self.assertRaises(ValueError) as ctx_list:
            list_google_video_models(user_id="bob")
        self.assertEqual(str(ctx_list.exception), "Add your Gemini key in AI Settings")

        prov = GoogleVideoProvider(user_id="bob")
        with self.assertRaises(ValueError) as ctx_prep:
            prov.prepare(
                run_ctx={"run_dir": self.run_dir, "user_id": "bob", "planned_durations": [4.0]},
                character=CharacterModel(),
            )
        self.assertEqual(str(ctx_prep.exception), "Add your Gemini key in AI Settings")

        with self.assertRaises(ValueError) as ctx_gen:
            prov.generate(
                scene={"id": 1, "narration": "hi", "visual_prompt": "neon cube", "duration_hint_s": 4.0},
                character=CharacterModel(),
                out_path=self.tmp_path / "out.mp4",
                target={"user_id": "bob"},
            )
        self.assertEqual(str(ctx_gen.exception), "Add your Gemini key in AI Settings")

        # Switching user on an existing provider instance must clear any cached owner key
        prov_cached = GoogleVideoProvider(user_id="local")
        prov_cached.api_key = OWNER_ENV_SECRETS["GEMINI_API_KEY"]
        prov_cached.resolved_model = "gemini-omni-1.2-flash"
        with self.assertRaises(ValueError) as ctx_switch:
            prov_cached.prepare(
                run_ctx={"run_dir": self.run_dir, "user_id": "bob", "planned_durations": [4.0]},
                character=CharacterModel(),
            )
        self.assertEqual(str(ctx_switch.exception), "Add your Gemini key in AI Settings")
        self._assert_no_owner_secrets(str(ctx_list.exception) + str(ctx_prep.exception) + str(ctx_gen.exception))

    def test_video_gen_agent_uses_bob_settings_and_refuses_google_video(self) -> None:
        # Local owner configures google_video, while bob configures ai_code with custom cap
        save_video_settings(
            {"video_engine": "google_video", "google_video_cost_cap_usd": 99.0},
            user_id="local",
            db_path=self.db_path,
        )
        save_video_settings(
            {"video_engine": "ai_code", "google_video_cost_cap_usd": 1.0},
            user_id="bob",
            db_path=self.db_path,
        )

        # Verify VideoGenAgent calls get_video_settings(user_id="bob")
        agent = VideoGenAgent()
        with mock.patch("core.settings.service.get_video_settings", wraps=__import__("core.settings.service", fromlist=["get_video_settings"]).get_video_settings) as spy_vs:
            res_ai = agent.run(self._make_task(video_engine=None))
            spy_vs.assert_any_call(user_id="bob")
        self.assertEqual(res_ai.status, "failed")
        self._assert_no_owner_secrets(f"{res_ai.summary}\n{res_ai.error}")

        # Explicit google_video override as bob must stop with exact message and zero HTTP
        res_gv = agent.run(self._make_task(video_engine="google_video"))
        self.assertEqual(res_gv.status, "failed")
        self.assertIn("Add your Gemini key in AI Settings", res_gv.error or "")
        self._assert_no_owner_secrets(f"{res_gv.summary}\n{res_gv.error}")

    def test_content_agent_as_bob_makes_no_http_and_ignores_owner_env_provider(self) -> None:
        res = ContentAgent().run(self._make_task())
        self.assertEqual(res.status, "failed")
        self._assert_no_owner_secrets(f"{res.summary}\n{res.error}")

    def test_qc_critic_as_bob_makes_no_http(self) -> None:
        out = run_advisory_critic(
            plan={"script": "Short test narration.", "caption": "Hook"},
            srt_text="1\n00:00:00,000 --> 00:00:02,000\nShort test narration.\n",
            checks_results=[],
            enabled_override=True,
            run_id="run_bob_1",
            user_id="bob",
        )
        self.assertIsInstance(out, dict)
        self._assert_no_owner_secrets(json.dumps(out))

    def test_posting_agent_instagram_and_youtube_as_bob(self) -> None:
        with mock.patch("database.get_setting", side_effect=lambda k: OWNER_ENV_SECRETS.get(k)):
            ig_rec = InstagramAdapter(user_id="bob").publish(
                str(self.video_path),
                "Hello world #Test",
                dry_run=False,
            )
            yt_rec = YouTubeAdapter(user_id="bob").publish(
                str(self.video_path),
                "Hello world",
                dry_run=False,
                title="Bob Video",
            )
            agent_res = PostingAgent(lock_path=self.tmp_path / "posting.lock").run(
                self._make_task(platforms=["instagram", "youtube"])
            )

        self.assertEqual(ig_rec.status, "failed")
        self.assertEqual(ig_rec.error, "Connect Instagram in Accounts")
        self.assertNotIn("META_ACCESS_TOKEN", ig_rec.error or "")

        self.assertEqual(yt_rec.status, "skipped")
        self.assertEqual(yt_rec.error, "skipped: YouTube not connected")

        result_json = (self.run_dir / "posting" / "result.json").read_text(encoding="utf-8")
        posts_by_platform = {p["platform"]: p for p in json.loads(result_json)["posts"]}
        self.assertEqual(posts_by_platform["instagram"]["error"], "Connect Instagram in Accounts")
        self.assertEqual(posts_by_platform["youtube"]["status"], "skipped")
        self.assertEqual(posts_by_platform["youtube"]["error"], "skipped: YouTube not connected")
        self._assert_no_owner_secrets(f"{ig_rec}\n{yt_rec}\n{agent_res}\n{result_json}")

    def test_insight_modules_as_bob_make_no_http_and_leak_no_keys(self) -> None:
        from insight import audience, recommend, tagging

        with self.assertRaises(Exception) as ctx_tag:
            tagging.classify_caption("Test caption", user_id="bob")
        with self.assertRaises(Exception) as ctx_aud:
            audience.classify_comments_batch([{"id": "c1", "text": "Nice!"}], user_id="bob")
        rec_res = recommend.call_gemini_wording("Test prompt", user_id="bob")
        self.assertIsNone(rec_res)
        self._assert_no_owner_secrets(f"{ctx_tag.exception}\n{ctx_aud.exception}\n{rec_res}")

    def test_providers_do_not_fall_back_to_env_when_explicit_empty_key_passed(self) -> None:
        with self.assertRaises(Exception) as ctx_g:
            _call_gemini_rest(
                model="gemini-2.5-flash",
                messages=[{"role": "user", "content": "hi"}],
                api_key="",
            )
        self._assert_no_owner_secrets(str(ctx_g.exception))

        # OpenAI-compat with explicit empty api_key must NOT read OPENAI_BASE_URL from env
        with mock.patch("core.llm.providers.requests.post", side_effect=RuntimeError("blocked")) as mock_post:
            with self.assertRaises(Exception):
                _call_openai_compat_rest(
                    model="gpt-4o-mini",
                    messages=[{"role": "user", "content": "hi"}],
                    api_key="",
                    base_url=None,
                )
            called_url = mock_post.call_args[0][0]
            self.assertTrue(called_url.startswith("https://api.openai.com/v1/"))
            self.assertNotIn("owner-proxy.invalid", called_url)
