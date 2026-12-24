"""Comprehensive unit tests for the Posting Agent, adapters, and lock."""
from __future__ import annotations

import json
import os
import platform
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

repo_root = str(Path(__file__).resolve().parents[3])
if repo_root in sys.path:
    sys.path.remove(repo_root)
sys.path.insert(0, repo_root)

import requests

import ig_service
import tunnel
from agents.posting.agent import PostingAgent
from agents.posting.lock import PublishLock, PublishLockError, map_ngrok_error
from agents.posting.platforms.instagram import InstagramAdapter
from agents.posting.platforms.youtube import YouTubeAdapter
from core.contracts import AgentResult, AgentTask, RunSpec
from core.platforms.base import PublishAdapter, PublishRecord
from core.runfolder import create_run
from core.testing import make_tiny_mp4


class FakeAdapter(PublishAdapter):
    """Configurable fake adapter for testing PostingAgent."""

    def __init__(self, platform: str, status: str = "published", error: str | None = None):
        super().__init__(platform=platform)
        self.target_status = status
        self.target_error = error
        self.call_count = 0
        self.last_text = None
        self.last_dry_run = None

    def publish(self, video_path: str, text: str, dry_run: bool = False, **kwargs) -> PublishRecord:
        self.call_count += 1
        self.last_text = text
        self.last_dry_run = dry_run
        return PublishRecord(
            platform=self.platform,
            status=self.target_status,
            platform_post_id=f"id_{self.platform}_123" if self.target_status == "published" else None,
            permalink=f"https://{self.platform}.com/post/123" if self.target_status == "published" else None,
            error=self.target_error,
        )


class TestPostingAgentSuite(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.base_dir = Path(self.tmp_dir.name)
        self.lock_file = self.base_dir / "test_posting.lock"

        # Create valid run directory
        self.spec = RunSpec(mode="generate", topic="AI Testing", platforms=["instagram"])
        self.run_id = create_run(self.spec, base_dir=self.base_dir)
        self.run_dir = self.base_dir / self.run_id

        # Setup approval.json
        approval_file = self.run_dir / "approval.json"
        approval_file.write_text(
            json.dumps({"approved": True, "reviewer": "tester", "timestamp": "2026-11-18T00:00:00Z"}),
            encoding="utf-8",
        )

        # Setup qc/report.json
        qc_dir = self.run_dir / "qc"
        qc_dir.mkdir(parents=True, exist_ok=True)
        (qc_dir / "report.json").write_text(
            json.dumps({"passed": True, "checks": [{"name": "aspect_ratio", "passed": True}]}),
            encoding="utf-8",
        )

        # Setup sync_merge/output.json & tiny video
        sync_dir = self.run_dir / "sync_merge"
        sync_dir.mkdir(parents=True, exist_ok=True)
        self.video_path = make_tiny_mp4(sync_dir / "final_video.mp4", seconds=0.5)
        (sync_dir / "output.json").write_text(
            json.dumps({"video_path": "sync_merge/final_video.mp4", "duration_s": 0.5}),
            encoding="utf-8",
        )

        # Setup content/plan.json
        content_dir = self.run_dir / "content"
        content_dir.mkdir(parents=True, exist_ok=True)
        (content_dir / "plan.json").write_text(
            json.dumps({
                "caption": "Base caption for testing",
                "hashtags": ["#ai", "#test"],
                "platform_text": {
                    "instagram": {"caption": "Custom IG caption #ai"},
                    "youtube": {"title": "YT Custom Title", "description": "YT Custom Description"},
                },
            }),
            encoding="utf-8",
        )

    def tearDown(self):
        self.tmp_dir.cleanup()

    def _make_task(self, spec: RunSpec | None = None) -> AgentTask:
        return AgentTask(
            run_id=self.run_id,
            run_dir=str(self.run_dir),
            spec=spec or self.spec,
        )

    # -------------------------------------------------------------
    # 1. Approval missing or not approved -> refused
    # -------------------------------------------------------------
    def test_approval_missing_refused(self):
        (self.run_dir / "approval.json").unlink()
        fake_ig = FakeAdapter("instagram")
        agent = PostingAgent(adapters={"instagram": fake_ig}, lock_path=self.lock_file)
        res = agent.run(self._make_task())

        self.assertEqual(res.status, "failed")
        self.assertIn("approval.json not found", res.error)
        self.assertEqual(fake_ig.call_count, 0)

    def test_approval_false_refused(self):
        (self.run_dir / "approval.json").write_text(
            json.dumps({"approved": False}), encoding="utf-8"
        )
        fake_ig = FakeAdapter("instagram")
        agent = PostingAgent(adapters={"instagram": fake_ig}, lock_path=self.lock_file)
        res = agent.run(self._make_task())

        self.assertEqual(res.status, "failed")
        self.assertIn("not approved", res.error)
        self.assertEqual(fake_ig.call_count, 0)

    # -------------------------------------------------------------
    # 2. QC missing or failed -> refused
    # -------------------------------------------------------------
    def test_qc_missing_refused(self):
        (self.run_dir / "qc" / "report.json").unlink()
        fake_ig = FakeAdapter("instagram")
        agent = PostingAgent(adapters={"instagram": fake_ig}, lock_path=self.lock_file)
        res = agent.run(self._make_task())

        self.assertEqual(res.status, "failed")
        self.assertIn("qc/report.json not found", res.error)
        self.assertEqual(fake_ig.call_count, 0)

    def test_qc_failed_refused(self):
        (self.run_dir / "qc" / "report.json").write_text(
            json.dumps({"passed": False}), encoding="utf-8"
        )
        fake_ig = FakeAdapter("instagram")
        agent = PostingAgent(adapters={"instagram": fake_ig}, lock_path=self.lock_file)
        res = agent.run(self._make_task())

        self.assertEqual(res.status, "failed")
        self.assertIn("passed is false", res.error)
        self.assertEqual(fake_ig.call_count, 0)

    # -------------------------------------------------------------
    # 3. Caption fallback (platform_text.instagram.caption -> caption)
    # -------------------------------------------------------------
    def test_caption_fallback(self):
        (self.run_dir / "content" / "plan.json").write_text(
            json.dumps({
                "caption": "Fallback Caption Only",
                "hashtags": ["#tag1"],
            }),
            encoding="utf-8",
        )
        fake_ig = FakeAdapter("instagram")
        agent = PostingAgent(adapters={"instagram": fake_ig}, lock_path=self.lock_file)
        res = agent.run(self._make_task())

        self.assertEqual(res.status, "ok")
        self.assertIn("Fallback Caption Only #tag1", fake_ig.last_text)

    # -------------------------------------------------------------
    # 4. Hashtag append + no duplicates (case-insensitive, normalise #)
    # -------------------------------------------------------------
    def test_hashtag_append_and_no_duplicates(self):
        (self.run_dir / "content" / "plan.json").write_text(
            json.dumps({
                "caption": "Exploring AI technology #AI today",
                "hashtags": ["#ai", "AI", "python", "#MachineLearning"],
            }),
            encoding="utf-8",
        )
        fake_ig = FakeAdapter("instagram")
        agent = PostingAgent(adapters={"instagram": fake_ig}, lock_path=self.lock_file)
        res = agent.run(self._make_task())

        self.assertEqual(res.status, "ok")
        text = fake_ig.last_text
        self.assertEqual(text.lower().count("#ai"), 1)
        self.assertIn("#python", text)
        self.assertIn("#MachineLearning", text)

    # -------------------------------------------------------------
    # 5. 2,200-char and 30-hashtag limits fail before network
    # -------------------------------------------------------------
    def test_caption_char_limit_fails_before_network(self):
        long_caption = "x" * 2201
        (self.run_dir / "content" / "plan.json").write_text(
            json.dumps({"caption": long_caption, "hashtags": []}), encoding="utf-8"
        )
        adapter = InstagramAdapter()
        with mock.patch("agents.posting.platforms.instagram.tunnel.start_file_server") as mock_server:
            res = adapter.publish(str(self.video_path), long_caption)
            self.assertEqual(res.status, "failed")
            self.assertIn("character limit", res.error)
            mock_server.assert_not_called()

    def test_caption_hashtag_limit_fails_before_network(self):
        many_tags = " ".join([f"#tag{i}" for i in range(31)])
        adapter = InstagramAdapter()
        with mock.patch("agents.posting.platforms.instagram.tunnel.start_file_server") as mock_server:
            res = adapter.publish(str(self.video_path), many_tags)
            self.assertEqual(res.status, "failed")
            self.assertIn("hashtag limit", res.error)
            mock_server.assert_not_called()

    # -------------------------------------------------------------
    # 6. Existing-video mode video path
    # -------------------------------------------------------------
    def test_existing_video_mode(self):
        custom_video = make_tiny_mp4(self.run_dir / "custom_input.mp4", seconds=0.5)
        spec = RunSpec(mode="video", video_path="custom_input.mp4", platforms=["instagram"])
        (self.run_dir / "sync_merge" / "output.json").unlink()

        fake_ig = FakeAdapter("instagram")
        agent = PostingAgent(adapters={"instagram": fake_ig}, lock_path=self.lock_file)
        res = agent.run(self._make_task(spec))

        self.assertEqual(res.status, "ok")
        self.assertEqual(fake_ig.call_count, 1)

    # -------------------------------------------------------------
    # 7. IG success writes post id + permalink
    # -------------------------------------------------------------
    @mock.patch("agents.posting.platforms.instagram.get_social_account")
    @mock.patch("agents.posting.platforms.instagram.tunnel.stop")
    @mock.patch("agents.posting.platforms.instagram.tunnel.check_public_url")
    @mock.patch("agents.posting.platforms.instagram.tunnel.url_name", return_value="final_video.mp4")
    @mock.patch("agents.posting.platforms.instagram.tunnel.open_tunnel", return_value="https://tunnel.ngrok-free.app")
    @mock.patch("agents.posting.platforms.instagram.tunnel.start_file_server")
    @mock.patch("agents.posting.platforms.instagram.ig_service.get_config", return_value=("graph.instagram.com", "v26.0", "https://graph.instagram.com/v26.0"))
    @mock.patch("agents.posting.platforms.instagram.ig_service._request", return_value={"permalink": "https://www.instagram.com/reel/Cxxxxxx/"})
    @mock.patch("agents.posting.platforms.instagram.ig_service.publish_reel", return_value="17999888777")
    def test_ig_success_writes_post_id_and_permalink(
        self, mock_pub, mock_req, mock_cfg, mock_srv, mock_open, mock_url, mock_check, mock_stop, mock_acct
    ):
        mock_acct.return_value = {
            "platform": "instagram",
            "account_id": "17841440000",
            "access_token": "IGAA_test_token_123",
            "expires_at": None,
            "source": "saved",
        }

        fake_httpd = mock.Mock()
        fake_httpd.server_address = ("127.0.0.1", 8080)
        mock_srv.return_value = fake_httpd

        adapter = InstagramAdapter()
        rec = adapter.publish(str(self.video_path), "Test caption #ai")

        self.assertEqual(rec.status, "published")
        self.assertEqual(rec.platform_post_id, "17999888777")
        self.assertEqual(rec.permalink, "https://www.instagram.com/reel/Cxxxxxx/")
        self.assertIsNone(rec.error)
        mock_stop.assert_called_once_with(fake_httpd)

    # -------------------------------------------------------------
    # 8. Permalink failure: status stays "published" with permalink null and note in error
    # -------------------------------------------------------------
    @mock.patch("agents.posting.platforms.instagram.get_social_account")
    @mock.patch("agents.posting.platforms.instagram.tunnel.stop")
    @mock.patch("agents.posting.platforms.instagram.tunnel.check_public_url")
    @mock.patch("agents.posting.platforms.instagram.tunnel.url_name", return_value="final_video.mp4")
    @mock.patch("agents.posting.platforms.instagram.tunnel.open_tunnel", return_value="https://tunnel.ngrok-free.app")
    @mock.patch("agents.posting.platforms.instagram.tunnel.start_file_server")
    @mock.patch("agents.posting.platforms.instagram.ig_service.get_config", return_value=("graph.instagram.com", "v26.0", "https://graph.instagram.com/v26.0"))
    @mock.patch("agents.posting.platforms.instagram.ig_service._request", side_effect=Exception("HTTP 500 permalink endpoint down"))
    @mock.patch("agents.posting.platforms.instagram.ig_service.publish_reel", return_value="17999888777")
    def test_permalink_failure_keeps_published(
        self, mock_pub, mock_req, mock_cfg, mock_srv, mock_open, mock_url, mock_check, mock_stop, mock_acct
    ):
        mock_acct.return_value = {
            "platform": "instagram",
            "account_id": "17841440000",
            "access_token": "IGAA_test_token_123",
        }

        fake_httpd = mock.Mock()
        fake_httpd.server_address = ("127.0.0.1", 8080)
        mock_srv.return_value = fake_httpd

        adapter = InstagramAdapter()
        rec = adapter.publish(str(self.video_path), "Test caption #ai")

        self.assertEqual(rec.status, "published")
        self.assertEqual(rec.platform_post_id, "17999888777")
        self.assertIsNone(rec.permalink)
        self.assertIsNotNone(rec.error)
        self.assertIn("failed to fetch permalink", rec.error)
        mock_stop.assert_called_once_with(fake_httpd)

    # -------------------------------------------------------------
    # 9. IG error mapped to readable string
    # -------------------------------------------------------------
    @mock.patch("agents.posting.platforms.instagram.get_social_account")
    @mock.patch("agents.posting.platforms.instagram.tunnel.stop")
    @mock.patch("agents.posting.platforms.instagram.tunnel.check_public_url")
    @mock.patch("agents.posting.platforms.instagram.tunnel.url_name", return_value="final_video.mp4")
    @mock.patch("agents.posting.platforms.instagram.tunnel.open_tunnel", return_value="https://tunnel.ngrok-free.app")
    @mock.patch("agents.posting.platforms.instagram.tunnel.start_file_server")
    @mock.patch(
        "agents.posting.platforms.instagram.ig_service.publish_reel",
        side_effect=ig_service.IGPublishError("Media container creation error", step="container"),
    )
    def test_ig_error_mapped(self, mock_pub, mock_srv, mock_open, mock_url, mock_check, mock_stop, mock_acct):
        mock_acct.return_value = {
            "platform": "instagram",
            "account_id": "17841440000",
            "access_token": "IGAA_test_token_123",
        }
        fake_httpd = mock.Mock()
        fake_httpd.server_address = ("127.0.0.1", 8080)
        mock_srv.return_value = fake_httpd

        adapter = InstagramAdapter()
        rec = adapter.publish(str(self.video_path), "Test caption")

        self.assertEqual(rec.status, "failed")
        self.assertIn("Instagram publish failed [container]: Media container creation error", rec.error)
        mock_stop.assert_called_once_with(fake_httpd)

    # -------------------------------------------------------------
    # 10. Tunnel closed on error
    # -------------------------------------------------------------
    @mock.patch("agents.posting.platforms.instagram.get_social_account")
    @mock.patch("agents.posting.platforms.instagram.tunnel.stop")
    @mock.patch("agents.posting.platforms.instagram.tunnel.check_public_url")
    @mock.patch("agents.posting.platforms.instagram.tunnel.url_name", return_value="final_video.mp4")
    @mock.patch("agents.posting.platforms.instagram.tunnel.open_tunnel", return_value="https://tunnel.ngrok-free.app")
    @mock.patch("agents.posting.platforms.instagram.tunnel.start_file_server")
    @mock.patch("agents.posting.platforms.instagram.ig_service.publish_reel", side_effect=RuntimeError("Fatal crash inside ig_service"))
    def test_tunnel_closed_on_error(self, mock_pub, mock_srv, mock_open, mock_url, mock_check, mock_stop, mock_acct):
        mock_acct.return_value = {
            "platform": "instagram",
            "account_id": "17841440000",
            "access_token": "IGAA_test_token_123",
        }
        fake_httpd = mock.Mock()
        fake_httpd.server_address = ("127.0.0.1", 8080)
        mock_srv.return_value = fake_httpd

        adapter = InstagramAdapter()
        rec = adapter.publish(str(self.video_path), "Test caption")

        self.assertEqual(rec.status, "failed")
        mock_stop.assert_called_once_with(fake_httpd)

    # -------------------------------------------------------------
    # 11. YouTube not configured -> skipped and stage not failed
    # -------------------------------------------------------------
    @mock.patch("agents.posting.platforms.youtube.db.get_setting", return_value=None)
    def test_youtube_not_configured_skipped_and_stage_not_failed(self, mock_setting):
        spec = RunSpec(platforms=["youtube"])
        agent = PostingAgent(lock_path=self.lock_file)
        res = agent.run(self._make_task(spec))

        self.assertEqual(res.status, "ok")
        result_file = self.run_dir / "posting" / "result.json"
        data = json.loads(result_file.read_text(encoding="utf-8"))
        self.assertEqual(len(data["posts"]), 1)
        post = data["posts"][0]
        self.assertEqual(post["platform"], "youtube")
        self.assertEqual(post["status"], "skipped")
        self.assertIn("not configured: Google OAuth not set up", post["error"])

    # -------------------------------------------------------------
    # 12. Partial (IG ok, other fails) -> stage failed
    # -------------------------------------------------------------
    def test_partial_stage_failed(self):
        fake_ig = FakeAdapter("instagram", status="published")
        fake_yt = FakeAdapter("youtube", status="failed", error="Upload quota exceeded")
        spec = RunSpec(platforms=["instagram", "youtube"])
        agent = PostingAgent(adapters={"instagram": fake_ig, "youtube": fake_yt}, lock_path=self.lock_file)
        res = agent.run(self._make_task(spec))

        self.assertEqual(res.status, "failed")
        self.assertIn("youtube: Upload quota exceeded", res.error)

        result_file = self.run_dir / "posting" / "result.json"
        data = json.loads(result_file.read_text(encoding="utf-8"))
        self.assertEqual(len(data["posts"]), 2)
        by_plat = {p["platform"]: p for p in data["posts"]}
        self.assertEqual(by_plat["instagram"]["status"], "published")
        self.assertEqual(by_plat["youtube"]["status"], "failed")

    # -------------------------------------------------------------
    # 13. Re-run skips published, retries failed
    # -------------------------------------------------------------
    def test_rerun_skips_published_retries_failed(self):
        posting_dir = self.run_dir / "posting"
        posting_dir.mkdir(parents=True, exist_ok=True)
        (posting_dir / "result.json").write_text(
            json.dumps({
                "posts": [
                    {
                        "platform": "instagram",
                        "status": "published",
                        "platform_post_id": "orig_ig_post_1",
                        "permalink": "https://instagram.com/reel/1",
                        "error": None,
                    },
                    {
                        "platform": "youtube",
                        "status": "failed",
                        "platform_post_id": None,
                        "permalink": None,
                        "error": "Temporary upload error",
                    },
                ]
            }),
            encoding="utf-8",
        )

        fake_ig = FakeAdapter("instagram", status="published")
        fake_yt = FakeAdapter("youtube", status="published")
        spec = RunSpec(platforms=["instagram", "youtube"])
        agent = PostingAgent(adapters={"instagram": fake_ig, "youtube": fake_yt}, lock_path=self.lock_file)
        res = agent.run(self._make_task(spec))

        self.assertEqual(res.status, "ok")
        self.assertEqual(fake_ig.call_count, 0)
        self.assertEqual(fake_yt.call_count, 1)

        result_data = json.loads((posting_dir / "result.json").read_text(encoding="utf-8"))
        by_plat = {p["platform"]: p for p in result_data["posts"]}
        self.assertEqual(by_plat["instagram"]["platform_post_id"], "orig_ig_post_1")
        self.assertEqual(by_plat["youtube"]["status"], "published")

    # -------------------------------------------------------------
    # 14. Dry run never counted as published
    # -------------------------------------------------------------
    def test_dry_run_never_counted_as_published(self):
        posting_dir = self.run_dir / "posting"
        posting_dir.mkdir(parents=True, exist_ok=True)
        (posting_dir / "result.json").write_text(
            json.dumps({
                "posts": [
                    {
                        "platform": "instagram",
                        "status": "dry_run",
                        "platform_post_id": None,
                        "permalink": "dry_run: caption",
                        "error": None,
                    }
                ]
            }),
            encoding="utf-8",
        )

        fake_ig = FakeAdapter("instagram", status="published")
        agent = PostingAgent(adapters={"instagram": fake_ig}, lock_path=self.lock_file)
        res = agent.run(self._make_task())

        self.assertEqual(res.status, "ok")
        self.assertEqual(fake_ig.call_count, 1)

    # -------------------------------------------------------------
    # 15. Lock held -> fail fast ("another publish is running")
    # -------------------------------------------------------------
    def test_lock_held_fails_fast(self):
        lock_data = {
            "run_id": "active_run_999",
            "pid": os.getpid(),
            "host": platform.node(),
            "start_time": "10:00:00 AM IST, 18 Nov 2026",
        }
        self.lock_file.write_text(json.dumps(lock_data), encoding="utf-8")

        fake_ig = FakeAdapter("instagram")
        agent = PostingAgent(adapters={"instagram": fake_ig}, lock_path=self.lock_file)
        res = agent.run(self._make_task())

        self.assertEqual(res.status, "failed")
        self.assertIn("another publish is running (run active_run_999)", res.error)
        self.assertEqual(fake_ig.call_count, 0)

    # -------------------------------------------------------------
    # 16. Stale lock taken over
    # -------------------------------------------------------------
    def test_stale_lock_taken_over(self):
        lock_data = {
            "run_id": "dead_run_111",
            "pid": 99999999,
            "host": platform.node(),
            "start_time": "08:00:00 AM IST, 18 Nov 2026",
        }
        self.lock_file.write_text(json.dumps(lock_data), encoding="utf-8")

        fake_ig = FakeAdapter("instagram")
        agent = PostingAgent(adapters={"instagram": fake_ig}, lock_path=self.lock_file)
        res = agent.run(self._make_task())

        self.assertEqual(res.status, "ok")
        self.assertEqual(fake_ig.call_count, 1)
        self.assertFalse(self.lock_file.exists())

    # -------------------------------------------------------------
    # 17. Lock released on exception
    # -------------------------------------------------------------
    def test_lock_released_on_exception(self):
        class ExplodingAdapter(PublishAdapter):
            def __init__(self):
                super().__init__("instagram")

            def publish(self, *args, **kwargs):
                raise RuntimeError("Catastrophic unexpected failure")

        agent = PostingAgent(adapters={"instagram": ExplodingAdapter()}, lock_path=self.lock_file)
        with self.assertRaises(RuntimeError):
            agent.run(self._make_task())

        self.assertFalse(self.lock_file.exists())

    # -------------------------------------------------------------
    # 18. ngrok session-limit error mapped
    # -------------------------------------------------------------
    def test_ngrok_session_limit_error_mapped(self):
        raw_err = (
            "TunnelError: Could not open ngrok tunnel: PyngrokNgrokHTTPError: "
            "ERR_NGROK_108 Your account is limited to 1 simultaneous ngrok agent sessions."
        )
        mapped = map_ngrok_error(raw_err)
        self.assertEqual(mapped, "shared ngrok account is in use — someone else is publishing")

    # -------------------------------------------------------------
    # 19. Dry run makes zero network/tunnel calls
    # -------------------------------------------------------------
    @mock.patch("agents.posting.platforms.instagram.get_social_account")
    @mock.patch("agents.posting.platforms.instagram.db.get_setting")
    def test_dry_run_makes_zero_network_or_tunnel_calls(self, mock_db, mock_acct):
        mock_acct.return_value = {
            "platform": "instagram",
            "account_id": "17841440000",
            "access_token": "IGAA_dry_run_token",
        }
        mock_db.side_effect = lambda k: {
            "NGROK_AUTHTOKEN": "dry_ngrok_token",
        }.get(k)

        with (
            mock.patch("agents.posting.platforms.instagram.tunnel.start_file_server") as mock_srv,
            mock.patch("agents.posting.platforms.instagram.tunnel.open_tunnel") as mock_tun,
            mock.patch("agents.posting.platforms.instagram.ig_service.publish_reel") as mock_pub,
        ):
            agent = PostingAgent(dry_run=True, lock_path=self.lock_file)
            res = agent.run(self._make_task())

            self.assertEqual(res.status, "ok")
            mock_srv.assert_not_called()
            mock_tun.assert_not_called()
            mock_pub.assert_not_called()
            self.assertFalse(self.lock_file.exists())

            result_file = self.run_dir / "posting" / "result.json"
            data = json.loads(result_file.read_text(encoding="utf-8"))
            post = data["posts"][0]
            self.assertEqual(post["status"], "dry_run")
            self.assertIsNone(post["error"])
            self.assertIn("dry_run: Custom IG caption #ai", post["permalink"])

    # -------------------------------------------------------------
    # 20. result.json matches README fields exactly
    # -------------------------------------------------------------
    def test_result_json_matches_readme_fields_exactly(self):
        fake_ig = FakeAdapter("instagram", status="published")
        agent = PostingAgent(adapters={"instagram": fake_ig}, lock_path=self.lock_file)
        agent.run(self._make_task())

        result_path = self.run_dir / "posting" / "result.json"
        self.assertTrue(result_path.exists())
        data = json.loads(result_path.read_text(encoding="utf-8"))

        self.assertIn("posts", data)
        self.assertIsInstance(data["posts"], list)
        expected_keys = {"platform", "status", "platform_post_id", "permalink", "error"}

        for p in data["posts"]:
            self.assertEqual(set(p.keys()), expected_keys)
            self.assertEqual(p["platform"], "instagram")
            self.assertEqual(p["status"], "published")

    # -------------------------------------------------------------
    # 21. CLI entrypoint test
    # -------------------------------------------------------------
    @mock.patch("agents.posting.platforms.instagram.get_social_account")
    @mock.patch("agents.posting.platforms.instagram.db.get_setting")
    def test_cli_runner(self, mock_db, mock_acct):
        from agents.posting.__main__ import main as cli_main

        mock_acct.return_value = {
            "platform": "instagram",
            "account_id": "17841440000",
            "access_token": "IGAA_dry_run_token",
        }
        mock_db.side_effect = lambda k: {
            "NGROK_AUTHTOKEN": "dry_ngrok_token",
        }.get(k)

        with mock.patch("sys.stdout") as mock_out:
            exit_code = cli_main([
                "--run", self.run_id,
                "--base-dir", str(self.base_dir),
                "--dry-run",
                "--platforms", "instagram",
            ])
            self.assertEqual(exit_code, 0)

    # -------------------------------------------------------------
    # 22. Instagram always uses ngrok even if PUBLISH_MODE=resumable
    # -------------------------------------------------------------
    @mock.patch("agents.posting.platforms.instagram.get_social_account")
    @mock.patch("agents.posting.platforms.instagram.tunnel.stop")
    @mock.patch("agents.posting.platforms.instagram.tunnel.check_public_url")
    @mock.patch("agents.posting.platforms.instagram.tunnel.url_name", return_value="final_video.mp4")
    @mock.patch("agents.posting.platforms.instagram.tunnel.open_tunnel", return_value="https://tunnel.ngrok-free.app")
    @mock.patch("agents.posting.platforms.instagram.tunnel.start_file_server")
    @mock.patch("agents.posting.platforms.instagram.ig_service.get_config", return_value=("graph.instagram.com", "v26.0", "https://graph.instagram.com/v26.0"))
    @mock.patch("agents.posting.platforms.instagram.ig_service._request", return_value={"permalink": "https://www.instagram.com/reel/Cxxxxxx/"})
    @mock.patch("agents.posting.platforms.instagram.ig_service.publish_reel", return_value="17999888777")
    @mock.patch("agents.posting.platforms.instagram.ig_service.publish_reel_local")
    def test_instagram_always_uses_ngrok_even_when_publish_mode_is_resumable(
        self, mock_local, mock_pub, mock_req, mock_cfg, mock_srv, mock_open, mock_url, mock_check, mock_stop, mock_acct
    ):
        # Set PUBLISH_MODE=resumable in env AND in mocked settings source
        old_mode = os.environ.get("PUBLISH_MODE")
        os.environ["PUBLISH_MODE"] = "resumable"
        try:
            mock_acct.return_value = {
                "platform": "instagram",
                "account_id": "17841440000",
                "access_token": "IGAA_test_token_123",
            }

            fake_httpd = mock.Mock()
            fake_httpd.server_address = ("127.0.0.1", 8080)
            mock_srv.return_value = fake_httpd

            adapter = InstagramAdapter()
            rec = adapter.publish(str(self.video_path), "Always ngrok #test")

            self.assertEqual(rec.status, "published")
            self.assertEqual(rec.platform_post_id, "17999888777")
            # Verify ngrok tunnel was started and used
            mock_srv.assert_called_once_with(str(self.video_path))
            mock_open.assert_called_once_with(8080)
            mock_pub.assert_called_once_with(
                video_url="https://tunnel.ngrok-free.app/final_video.mp4",
                caption="Always ngrok #test",
                publish=True,
            )
            # Verify resumable upload was NEVER called
            mock_local.assert_not_called()
        finally:
            if old_mode is not None:
                os.environ["PUBLISH_MODE"] = old_mode
            else:
                os.environ.pop("PUBLISH_MODE", None)

    # -------------------------------------------------------------
    # 23. Status normalisation: adapter 'ok' mapped to 'published'
    # -------------------------------------------------------------
    def test_status_normalisation_adapter_ok_mapped_to_published(self):
        fake_ig = FakeAdapter("instagram", status="ok")
        agent = PostingAgent(adapters={"instagram": fake_ig}, lock_path=self.lock_file)
        res = agent.run(self._make_task())

        self.assertEqual(res.status, "ok")
        result_file = self.run_dir / "posting" / "result.json"
        data = json.loads(result_file.read_text(encoding="utf-8"))
        self.assertEqual(len(data["posts"]), 1)
        # Must be normalized to 'published' in result.json
        self.assertEqual(data["posts"][0]["status"], "published")

    # -------------------------------------------------------------
    # 24. Status normalisation: legacy 'ok' read as published and normalized
    # -------------------------------------------------------------
    def test_status_normalisation_legacy_ok_treated_as_published_and_normalized(self):
        posting_dir = self.run_dir / "posting"
        posting_dir.mkdir(parents=True, exist_ok=True)
        (posting_dir / "result.json").write_text(
            json.dumps({
                "posts": [
                    {
                        "platform": "instagram",
                        "status": "ok",
                        "platform_post_id": "legacy_post_1",
                        "permalink": "https://instagram.com/reel/legacy",
                        "error": None,
                    }
                ]
            }),
            encoding="utf-8",
        )

        fake_ig = FakeAdapter("instagram", status="published")
        agent = PostingAgent(adapters={"instagram": fake_ig}, lock_path=self.lock_file)
        res = agent.run(self._make_task())

        self.assertEqual(res.status, "ok")
        # Must not re-publish (idempotent skip)
        self.assertEqual(fake_ig.call_count, 0)

        # Output in result.json must have normalized 'ok' to 'published'
        data = json.loads((posting_dir / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(data["posts"][0]["status"], "published")
        self.assertEqual(data["posts"][0]["platform_post_id"], "legacy_post_1")

    # -------------------------------------------------------------
    # 25. Uncertain media_publish outcomes -> status="unknown"
    # -------------------------------------------------------------
    def _run_ig_adapter_with_publish_error(self, side_effect):
        fake_httpd = mock.Mock()
        fake_httpd.server_address = ("127.0.0.1", 8080)
        with (
            mock.patch("agents.posting.platforms.instagram.get_social_account") as mock_acct,
            mock.patch("agents.posting.platforms.instagram.tunnel.stop") as mock_stop,
            mock.patch("agents.posting.platforms.instagram.tunnel.check_public_url"),
            mock.patch("agents.posting.platforms.instagram.tunnel.url_name", return_value="final_video.mp4"),
            mock.patch("agents.posting.platforms.instagram.tunnel.open_tunnel", return_value="https://tunnel.ngrok-free.app"),
            mock.patch("agents.posting.platforms.instagram.tunnel.start_file_server", return_value=fake_httpd),
            mock.patch("agents.posting.platforms.instagram.ig_service.publish_reel", side_effect=side_effect),
        ):
            mock_acct.return_value = {
                "platform": "instagram",
                "account_id": "17841440000",
                "access_token": "IGAA_test_token_123",
            }
            adapter = InstagramAdapter()
            rec = adapter.publish(str(self.video_path), "Test caption #ai")
            mock_stop.assert_called_once_with(fake_httpd)
            return rec

    def test_media_publish_timeout_returns_unknown(self):
        err = ig_service.IGPublishError(
            "POST /17841440000/media_publish failed: Read timed out",
            status_code=None,
            transient=True,
            step="publish",
        )
        rec = self._run_ig_adapter_with_publish_error(err)
        self.assertEqual(rec.status, "unknown")
        self.assertIn("check Instagram first", rec.error)
        self.assertIn("media_publish", rec.error)

    def test_media_publish_direct_timeout_returns_unknown(self):
        rec = self._run_ig_adapter_with_publish_error(requests.Timeout("Read timed out"))
        self.assertEqual(rec.status, "unknown")
        self.assertIn("check Instagram first", rec.error)

    def test_media_publish_http_5xx_returns_unknown(self):
        for code in (500, 502, 503):
            with self.subTest(status_code=code):
                err = ig_service.IGPublishError(
                    f"POST /17841440000/media_publish -> HTTP {code}: upstream error",
                    status_code=code,
                    transient=True,
                    step="publish",
                )
                rec = self._run_ig_adapter_with_publish_error(err)
                self.assertEqual(rec.status, "unknown")
                self.assertIn("check Instagram first", rec.error)

    def test_media_publish_connection_drop_returns_unknown(self):
        rec = self._run_ig_adapter_with_publish_error(requests.ConnectionError("Connection reset by peer"))
        self.assertEqual(rec.status, "unknown")
        self.assertIn("check Instagram first", rec.error)

    def test_media_publish_returned_no_id_returns_unknown(self):
        err = ig_service.IGPublishError(
            "media_publish returned no id",
            status_code=200,
            transient=False,
            step="publish",
        )
        rec = self._run_ig_adapter_with_publish_error(err)
        self.assertEqual(rec.status, "unknown")
        self.assertIn("check Instagram first", rec.error)

    def test_pre_publish_failures_stay_failed(self):
        for step in ("container", "poll", "upload", "setup"):
            with self.subTest(step=step):
                err = ig_service.IGPublishError(
                    f"Transient error during {step}",
                    status_code=503,
                    transient=True,
                    step=step,
                )
                rec = self._run_ig_adapter_with_publish_error(err)
                self.assertEqual(rec.status, "failed")
                self.assertIn(f"[{step}]", rec.error)

        conn_err = requests.ConnectionError("Connection dropped during container create")
        conn_err.step = "container"
        rec = self._run_ig_adapter_with_publish_error(conn_err)
        self.assertEqual(rec.status, "failed")
        self.assertIn("[container]", rec.error)

    def test_media_publish_definite_4xx_stays_failed(self):
        err = ig_service.IGPublishError(
            "POST /17841440000/media_publish -> HTTP 400: Invalid parameter",
            status_code=400,
            transient=False,
            step="publish",
        )
        rec = self._run_ig_adapter_with_publish_error(err)
        self.assertEqual(rec.status, "failed")
        self.assertIn("Instagram publish failed [publish]", rec.error)

    def test_agent_writes_unknown_and_fails_with_publish_uncertain(self):
        fake_ig = FakeAdapter(
            "instagram",
            status="unknown",
            error="Instagram media_publish outcome uncertain — check Instagram first: timeout",
        )
        agent = PostingAgent(adapters={"instagram": fake_ig}, lock_path=self.lock_file)
        res = agent.run(self._make_task())

        self.assertEqual(res.status, "failed")
        self.assertEqual(res.error, "PUBLISH_UNCERTAIN: Check Instagram first before retrying.")
        result_file = self.run_dir / "posting" / "result.json"
        self.assertEqual(res.outputs["result"], str(result_file))
        data = json.loads(result_file.read_text(encoding="utf-8"))
        self.assertEqual(data["posts"][0]["status"], "unknown")

    def test_existing_result_unknown_refuses_automatic_republish(self):
        posting_dir = self.run_dir / "posting"
        posting_dir.mkdir(parents=True, exist_ok=True)
        result_file = posting_dir / "result.json"
        result_file.write_text(
            json.dumps({
                "posts": [
                    {
                        "platform": "instagram",
                        "status": "unknown",
                        "platform_post_id": None,
                        "permalink": None,
                        "error": "Instagram media_publish outcome uncertain — check Instagram first: timed out",
                    }
                ]
            }),
            encoding="utf-8",
        )

        fake_ig = FakeAdapter("instagram", status="published")
        agent = PostingAgent(adapters={"instagram": fake_ig}, lock_path=self.lock_file)
        res = agent.run(self._make_task())

        self.assertEqual(res.status, "failed")
        self.assertIn("PUBLISH_UNCERTAIN", res.error)
        self.assertIn("Check Instagram first", res.error)
        self.assertEqual(fake_ig.call_count, 0)
        # Ensure existing result.json was preserved with status="unknown"
        data = json.loads(result_file.read_text(encoding="utf-8"))
        self.assertEqual(data["posts"][0]["status"], "unknown")

    def test_agent_unknown_takes_precedence_over_failed(self):
        fake_ig = FakeAdapter("instagram", status="unknown", error="uncertain")
        fake_yt = FakeAdapter("youtube", status="failed", error="quota exceeded")
        spec = RunSpec(platforms=["instagram", "youtube"])
        agent = PostingAgent(adapters={"instagram": fake_ig, "youtube": fake_yt}, lock_path=self.lock_file)
        res = agent.run(self._make_task(spec))

        self.assertEqual(res.status, "failed")
        self.assertEqual(res.error, "PUBLISH_UNCERTAIN: Check Instagram first before retrying.")
        result_file = self.run_dir / "posting" / "result.json"
        by_plat = {p["platform"]: p for p in json.loads(result_file.read_text(encoding="utf-8"))["posts"]}
        self.assertEqual(by_plat["instagram"]["status"], "unknown")
        self.assertEqual(by_plat["youtube"]["status"], "failed")

    # -------------------------------------------------------------
    # 26. Per-user social account credentials & isolation
    # -------------------------------------------------------------
    def test_instagram_adapter_uses_per_user_credentials_without_modifying_ig_service(self):
        from cryptography.fernet import Fernet
        from core.settings import service as settings_service

        master_key = Fernet.generate_key().decode("utf-8")
        db_path = self.base_dir / "social_core.db"
        token_a = "IGAA_USER_A_TOKEN_SECRET_1111"
        token_b = "IGAA_USER_B_TOKEN_SECRET_2222"
        env_token = "IGAA_SERVER_ENV_TOKEN_9999"

        recorded_calls = []

        def fake_requests_request(method, url, timeout=None, **kwargs):
            recorded_calls.append({"method": method, "url": url, "params": kwargs.get("params"), "data": kwargs.get("data")})
            resp = mock.Mock()
            resp.ok = True
            resp.status_code = 200
            if url.endswith("/media"):
                resp.json.return_value = {"id": "container_1"}
            elif url.endswith("/container_1"):
                resp.json.return_value = {"status_code": "FINISHED"}
            elif url.endswith("/media_publish"):
                resp.json.return_value = {"id": "media_published_1"}
            else:
                resp.json.return_value = {"permalink": "https://www.instagram.com/reel/multiuser/"}
            return resp

        fake_httpd = mock.Mock()
        fake_httpd.server_address = ("127.0.0.1", 8080)
        orig_get_creds = ig_service.get_credentials

        with (
            mock.patch.dict(
                os.environ,
                {
                    "SETTINGS_MASTER_KEY": master_key,
                    "META_ACCESS_TOKEN": env_token,
                    "IG_USER_ID": "99999999999",
                },
                clear=False,
            ),
            mock.patch("agents.posting.platforms.instagram.tunnel.stop"),
            mock.patch("agents.posting.platforms.instagram.tunnel.check_public_url"),
            mock.patch("agents.posting.platforms.instagram.tunnel.url_name", return_value="final_video.mp4"),
            mock.patch("agents.posting.platforms.instagram.tunnel.open_tunnel", return_value="https://tunnel.ngrok-free.app"),
            mock.patch("agents.posting.platforms.instagram.tunnel.start_file_server", return_value=fake_httpd),
            mock.patch.object(ig_service.requests, "request", side_effect=fake_requests_request),
            mock.patch("ig_service.get_config", return_value=("graph.instagram.com", "v26.0", "https://graph.instagram.com/v26.0")),
        ):
            settings_service.set_social_account(
                "instagram", "11111111111", token_a, user_id="user-a", db_path=db_path
            )
            settings_service.set_social_account(
                "instagram", "22222222222", token_b, user_id="user-b", db_path=db_path
            )

            # user-a posts with user-a creds
            adapter_a = InstagramAdapter(user_id="user-a", db_path=db_path)
            rec_a = adapter_a.publish(str(self.video_path), "Post from A #a")
            self.assertEqual(rec_a.status, "published")
            self.assertIs(ig_service.get_credentials, orig_get_creds)

            calls_a = list(recorded_calls)
            recorded_calls.clear()
            self.assertTrue(any("11111111111/media" in c["url"] for c in calls_a))
            self.assertTrue(any((c["data"] or {}).get("access_token") == token_a for c in calls_a))
            self.assertFalse(any(token_b in str(c) or env_token in str(c) for c in calls_a))

            # user-b posts with user-b creds
            adapter_b = InstagramAdapter(user_id="user-b", db_path=db_path)
            rec_b = adapter_b.publish(str(self.video_path), "Post from B #b")
            self.assertEqual(rec_b.status, "published")
            self.assertIs(ig_service.get_credentials, orig_get_creds)

            calls_b = list(recorded_calls)
            recorded_calls.clear()
            self.assertTrue(any("22222222222/media" in c["url"] for c in calls_b))
            self.assertTrue(any((c["data"] or {}).get("access_token") == token_b for c in calls_b))
            self.assertFalse(any(token_a in str(c) or env_token in str(c) for c in calls_b))

            # user-c has no saved account and MUST NOT fall back to server .env
            adapter_c = InstagramAdapter(user_id="user-c", db_path=db_path)
            rec_c = adapter_c.publish(str(self.video_path), "Post from C #c")
            self.assertEqual(rec_c.status, "failed")
            self.assertEqual(rec_c.error, "Connect Instagram in Accounts")
            self.assertEqual(recorded_calls, [])

    def test_posting_agent_passes_user_id_and_supports_legacy_fake_adapter(self):
        # Adapter without user_id parameter still works
        class StrictLegacyAdapter(PublishAdapter):
            def __init__(self):
                super().__init__(platform="instagram")
                self.called = False

            def publish(self, video_path: str, text: str, dry_run: bool = False) -> PublishRecord:
                self.called = True
                return PublishRecord(platform="instagram", status="published", platform_post_id="leg_1")

        legacy = StrictLegacyAdapter()
        agent = PostingAgent(adapters={"instagram": legacy}, lock_path=self.lock_file)
        task = AgentTask(run_id=self.run_id, run_dir=str(self.run_dir), spec=self.spec, user_id="user-z")
        res = agent.run(task)
        self.assertEqual(res.status, "ok")
        self.assertTrue(legacy.called)

        # Default adapter receives user_id from task
        with mock.patch("agents.posting.agent.InstagramAdapter") as mock_cls:
            mock_inst = mock.Mock()
            mock_inst.publish.return_value = PublishRecord(
                platform="instagram", status="published", platform_post_id="u_1"
            )
            mock_cls.return_value = mock_inst
            agent2 = PostingAgent(lock_path=self.lock_file)
            (self.run_dir / "posting" / "result.json").unlink()
            res2 = agent2.run(task)
            self.assertEqual(res2.status, "ok")
            mock_cls.assert_called_once_with(user_id="user-z")


if __name__ == "__main__":
    unittest.main()
