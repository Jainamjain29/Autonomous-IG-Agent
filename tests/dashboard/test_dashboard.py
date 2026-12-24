"""Unit and Streamlit AppTest tests for the unified dashboard."""
from __future__ import annotations

import io
import json
import os
import re
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from streamlit.testing.v1 import AppTest

from core.contracts import AgentResult, RunSpec
from core.pipeline import approve
from core.runfolder import create_run, get_run_dir, load_run, save_run, update_stage_status
from dashboard.helpers import (
    DEFAULT_ALLOWED_IMAGE_EXTS,
    DEFAULT_ALLOWED_VIDEO_EXTS,
    build_instagram_caption,
    estimate_google_video_max_cost,
    extract_ai_suggestions,
    format_ist_12h,
    needs_publish_recovery,
    parse_hashtags,
    save_plan_edits,
    save_uploaded_file,
    strip_trailing_hashtags,
    translate_error_message,
)

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
APP_PATH = str(REPO_ROOT / "dashboard" / "app.py")


class _FakeUpload:
    """Minimal Streamlit UploadedFile stand-in."""

    def __init__(self, name: str, data: bytes):
        self.name = name
        self._data = data

    def getvalue(self) -> bytes:
        return self._data

    def getbuffer(self) -> memoryview:
        return memoryview(self._data)


def _seed_run(
    base_dir: Path,
    *,
    status: str = "PENDING_APPROVAL",
    mode: str = "generate",
    topic: str = "AI Agents 101",
    platforms: list[str] | None = None,
    qc_passed: bool = True,
    qc_checks: list[dict] | None = None,
    ai_suggestions: list[dict] | None = None,
    caption: str = "Build smarter workflows today!",
    hashtags: list[str] | None = None,
    youtube_title: str = "AI Agents Explained",
    youtube_description: str = "Quick breakdown of multi-agent automation.",
    posting_result: dict | None = None,
    error: str | None = None,
    worker_pid: int | None = None,
) -> str:
    spec = RunSpec(
        mode=mode,
        topic=topic,
        platforms=platforms or ["instagram", "youtube"],
    )
    run_id = create_run(spec, base_dir=base_dir)
    run_dir = get_run_dir(run_id, base_dir=base_dir)

    # content/plan.json
    content_dir = run_dir / "content"
    content_dir.mkdir(parents=True, exist_ok=True)
    plan_data = {
        "caption": caption,
        "title": youtube_title,
        "hashtags": hashtags if hashtags is not None else ["#ai", "#automation", "#coding"],
        "scenes": [{"id": 1, "narration": "Hello world", "visual_prompt": "Tech scene", "duration_hint_s": 5.0}],
        "platform_text": {
            "instagram": {"caption": caption},
            "youtube": {"title": youtube_title, "description": youtube_description},
        },
    }
    (content_dir / "plan.json").write_text(json.dumps(plan_data, indent=2), encoding="utf-8")

    # qc/report.json
    qc_dir = run_dir / "qc"
    qc_dir.mkdir(parents=True, exist_ok=True)
    checks = qc_checks if qc_checks is not None else [
        {
            "name": "text_instagram_caption_present",
            "passed": qc_passed,
            "severity": "blocker",
            "detail": "Instagram caption checked" if qc_passed else "Instagram caption is empty or missing",
        },
        {
            "name": "text_instagram_hook_length",
            "passed": False,
            "severity": "warn",
            "detail": "Hook is slightly long for feed preview",
        },
    ]
    report_data = {
        "passed": qc_passed,
        "checks": checks,
        "ai_review": {
            "enabled": True,
            "model": "gemini-2.5-flash",
            "suggestions": ai_suggestions
            if ai_suggestions is not None
            else [
                {"area": "hook", "suggestion": "Start with a concrete statistic in the first 2 seconds."},
                {"area": "hashtags", "suggestion": "Replace broad tags with niche creator tags."},
            ],
            "error": None,
        },
    }
    (qc_dir / "report.json").write_text(json.dumps(report_data, indent=2), encoding="utf-8")

    # posting/result.json
    if posting_result is not None:
        posting_dir = run_dir / "posting"
        posting_dir.mkdir(parents=True, exist_ok=True)
        (posting_dir / "result.json").write_text(json.dumps(posting_result, indent=2), encoding="utf-8")

    # Update stages & status
    update_stage_status(run_dir, "content", "ok", summary="Plan generated")
    update_stage_status(run_dir, "video_gen", "ok", summary="Clips generated")
    update_stage_status(run_dir, "sync_merge", "ok", summary="Merged video")
    update_stage_status(
        run_dir,
        "qc",
        "ok" if qc_passed else "failed",
        summary="QC passed" if qc_passed else "QC failed",
        outputs={"report": str(qc_dir / "report.json")},
    )
    if status == "COMPLETED":
        update_stage_status(run_dir, "posting", "ok", summary="Published")

    meta = load_run(run_dir)
    if status == "APPROVED":
        meta["status"] = "PENDING_APPROVAL"
        save_run(run_dir, meta)
        approve(run_id, reviewer="tester", base_dir=base_dir)
        meta = load_run(run_dir)
    else:
        meta["status"] = status
        if error:
            meta["error"] = error
        meta["worker_pid"] = worker_pid
        save_run(run_dir, meta)

    return run_id


class TestDashboardHelpers(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_format_ist_12h(self) -> None:
        self.assertEqual(format_ist_12h("2026-12-23T10:15:00+00:00"), "03:45 PM IST, 23 Dec 2026")
        self.assertEqual(format_ist_12h("2026-12-23T10:15:00Z"), "03:45 PM IST, 23 Dec 2026")
        self.assertEqual(
            format_ist_12h(datetime(2026, 12, 23, 0, 5, 0, tzinfo=timezone.utc)),
            "05:35 AM IST, 23 Dec 2026",
        )
        self.assertEqual(format_ist_12h(datetime(2026, 12, 23, 18, 30, 0)), "12:00 AM IST, 24 Dec 2026")
        self.assertEqual(format_ist_12h(None), "—")
        self.assertEqual(format_ist_12h("not-a-date"), "not-a-date")

    def test_save_uploaded_file_uses_uuid_and_sanitizes_ext(self) -> None:
        run_id = create_run(RunSpec(mode="video"), base_dir=self.base_dir)
        upload = _FakeUpload("../../evil/path/my clip.MP4", b"fake-video-bytes")
        saved = save_uploaded_file(
            upload,
            run_id=run_id,
            base_dir=self.base_dir,
            allowed_extensions=DEFAULT_ALLOWED_VIDEO_EXTS,
            default_ext=".mp4",
        )
        expected_parent = (get_run_dir(run_id, base_dir=self.base_dir) / "uploads").resolve()
        self.assertEqual(saved.parent, expected_parent)
        self.assertRegex(saved.name, r"^upload_[0-9a-f]{32}\.mp4$")
        self.assertNotIn("evil", saved.name)
        self.assertNotIn("my clip", saved.name)
        self.assertEqual(saved.read_bytes(), b"fake-video-bytes")

        # File-like object support
        saved_img = save_uploaded_file(
            io.BytesIO(b"png-bytes"),
            run_id=run_id,
            base_dir=self.base_dir,
            allowed_extensions=DEFAULT_ALLOWED_IMAGE_EXTS,
            default_ext=".png",
            filename="avatar.png",
        )
        self.assertRegex(saved_img.name, r"^upload_[0-9a-f]{32}\.png$")
        self.assertEqual(saved_img.read_bytes(), b"png-bytes")

    def test_estimate_google_video_max_cost(self) -> None:
        # Real core.settings.service.get_video_settings() schema (capped: 8 * 10 * 0.10 = 8.0 > 5.0)
        est_real = estimate_google_video_max_cost(
            {
                "google_video_max_clips": 8,
                "google_video_cost_per_second_usd": 0.10,
                "google_video_cost_cap_usd": 5.0,
            }
        )
        self.assertEqual(est_real["max_clips"], 8)
        self.assertAlmostEqual(est_real["raw_max_usd"], 8.0)
        self.assertAlmostEqual(est_real["cost_cap_usd"], 5.0)
        self.assertAlmostEqual(est_real["effective_max_usd"], 5.0)
        self.assertTrue(est_real["capped"])
        self.assertIn("10s", est_real["formula"])

        # Short per-second schema (capped)
        est = estimate_google_video_max_cost(
            {"max_clips": 5, "cost_per_second_usd": 0.20, "cost_cap_usd": 6.0}
        )
        self.assertEqual(est["max_clips"], 5)
        self.assertAlmostEqual(est["raw_max_usd"], 10.0)
        self.assertAlmostEqual(est["cost_cap_usd"], 6.0)
        self.assertAlmostEqual(est["effective_max_usd"], 6.0)
        self.assertTrue(est["capped"])
        self.assertIn("10s", est["formula"])

        # Per-second schema (uncapped)
        est_uncapped = estimate_google_video_max_cost(
            {"max_clips": 3, "cost_per_second_usd": 0.10, "cost_cap_usd": 10.0}
        )
        self.assertAlmostEqual(est_uncapped["raw_max_usd"], 3.0)
        self.assertAlmostEqual(est_uncapped["effective_max_usd"], 3.0)
        self.assertFalse(est_uncapped["capped"])

        # Fallback to legacy veo_cost_per_clip_usd schema
        est_legacy = estimate_google_video_max_cost(
            {"veo_max_clips": 4, "veo_cost_per_clip_usd": 0.75, "veo_cost_cap_usd": 5.0}
        )
        self.assertAlmostEqual(est_legacy["raw_max_usd"], 3.0)
        self.assertAlmostEqual(est_legacy["effective_max_usd"], 3.0)
        self.assertFalse(est_legacy["capped"])

        # Default cost_per_second_usd is 0.07 (720p Omni rate)
        est_default = estimate_google_video_max_cost({"google_video_max_clips": 8, "google_video_cost_cap_usd": 10.0})
        self.assertAlmostEqual(est_default["cost_per_second_usd"], 0.07)
        self.assertAlmostEqual(est_default["raw_max_usd"], 5.6)
        self.assertAlmostEqual(est_default["effective_max_usd"], 5.6)
        self.assertFalse(est_default["capped"])

    def test_needs_publish_recovery(self) -> None:
        self.assertTrue(needs_publish_recovery({"status": "PUBLISH_UNCERTAIN", "worker_pid": os.getpid()}))
        self.assertTrue(needs_publish_recovery({"status": "PUBLISHING", "worker_pid": None}))
        with patch("dashboard.helpers.is_pid_alive", return_value=False):
            self.assertTrue(needs_publish_recovery({"status": "PUBLISHING", "worker_pid": 999999}))
        with patch("dashboard.helpers.is_pid_alive", return_value=True):
            self.assertFalse(needs_publish_recovery({"status": "PUBLISHING", "worker_pid": 12345}))
        self.assertFalse(needs_publish_recovery({"status": "APPROVED", "worker_pid": None}))
        self.assertFalse(needs_publish_recovery({"status": "FAILED", "worker_pid": None}))

    def test_parse_hashtags_dedupes_case_insensitive(self) -> None:
        tags = parse_hashtags("ai, #AI  #Coding\n#coding; python")
        self.assertEqual(tags, ["#ai", "#Coding", "#python"])

    def test_strip_trailing_hashtags(self) -> None:
        self.assertEqual(
            strip_trailing_hashtags("Build smarter workflows today!\n\n#OldTag #SecondTag"),
            "Build smarter workflows today!",
        )
        self.assertEqual(
            strip_trailing_hashtags("Great tip! #OldTag #AnotherTag"),
            "Great tip!",
        )
        self.assertEqual(
            strip_trailing_hashtags("I love #Python for AI.\nMore context here.\n\n#OldTag #DropMe"),
            "I love #Python for AI.\nMore context here.",
        )
        self.assertEqual(strip_trailing_hashtags("#OnlyTags #Here"), "")
        self.assertEqual(strip_trailing_hashtags(""), "")

    def test_build_instagram_caption(self) -> None:
        self.assertEqual(
            build_instagram_caption("Hello world!\n\n#OldTag", ["#NewTag", "newtag", "#Extra"]),
            "Hello world!\n\n#NewTag #Extra",
        )
        self.assertEqual(build_instagram_caption("Hello world!", []), "Hello world!")
        self.assertEqual(build_instagram_caption("", ["#OnlyTag"]), "#OnlyTag")

    def test_extract_ai_suggestions_structured(self) -> None:
        report = {
            "ai_review": {
                "suggestions": [
                    {"area": "hook", "suggestion": "Shorten opening sentence."},
                    {"area": "pacing", "suggestion": "Cut pause after scene 2."},
                ]
            }
        }
        self.assertEqual(
            extract_ai_suggestions(report),
            [
                {"area": "hook", "suggestion": "Shorten opening sentence."},
                {"area": "pacing", "suggestion": "Cut pause after scene 2."},
            ],
        )
        self.assertEqual(extract_ai_suggestions({"ai_review": {"suggestions": "not json"}}), [])

    def test_translate_error_message(self) -> None:
        msg = translate_error_message("Publish refused: content/plan.json changed since approval (sha256 mismatch).")
        self.assertIn("changed after you approved", msg)
        self.assertIn("sha256 mismatch", msg)

    def test_save_plan_edits_updates_plan_invalidates_approval_and_reruns_qc(self) -> None:
        run_id = _seed_run(self.base_dir, status="APPROVED", qc_passed=True)
        run_dir = get_run_dir(run_id, base_dir=self.base_dir)
        self.assertEqual(load_run(run_dir)["status"], "APPROVED")

        fake_qc_result = AgentResult(
            status="failed",
            outputs={"report": str(run_dir / "qc" / "report.json")},
            summary="QC failed on 1 blocker(s)",
            error="QC failed on 1 blocker(s): text_instagram_hashtags_max",
        )

        def _fake_qc_run(qc_self, task):
            # Confirm plan.json was updated before QC ran
            plan_now = json.loads((Path(task.run_dir) / "content" / "plan.json").read_text(encoding="utf-8"))
            self.assertEqual(plan_now["caption"], "Updated caption")
            self.assertEqual(plan_now["hashtags"], ["#one", "#two", "#three", "#four", "#five", "#six"])
            (Path(task.run_dir) / "qc" / "report.json").write_text(
                json.dumps(
                    {
                        "passed": False,
                        "checks": [
                            {
                                "name": "text_instagram_hashtags_max",
                                "passed": False,
                                "severity": "blocker",
                                "detail": "Too many hashtags (6 > 5)",
                            }
                        ],
                        "ai_review": {"enabled": False, "model": "", "suggestions": [], "error": None},
                    }
                ),
                encoding="utf-8",
            )
            return fake_qc_result

        with patch("agents.qc.agent.QCAgent.run", _fake_qc_run):
            result = save_plan_edits(
                run_id=run_id,
                caption="Updated caption",
                hashtags_text="#one one #two #three #four #five #six",
                youtube_title="New YT Title",
                youtube_description="New YT Description",
                base_dir=self.base_dir,
            )

        self.assertTrue(result["approval_invalidated"])
        self.assertFalse(result["qc_report"]["passed"])

        # Prior approval must be revoked and status returned to PENDING_APPROVAL
        meta = load_run(run_dir)
        self.assertEqual(meta["status"], "PENDING_APPROVAL")
        self.assertEqual(meta["stages"]["qc"]["status"], "failed")
        approval_data = json.loads((run_dir / "approval.json").read_text(encoding="utf-8"))
        self.assertFalse(approval_data["approved"])

        plan_saved = json.loads((run_dir / "content" / "plan.json").read_text(encoding="utf-8"))
        self.assertEqual(plan_saved["caption"], "Updated caption")
        self.assertEqual(
            plan_saved["platform_text"]["instagram"]["caption"],
            "Updated caption\n\n#one #two #three #four #five #six",
        )
        self.assertEqual(plan_saved["platform_text"]["youtube"]["title"], "New YT Title")
        self.assertEqual(plan_saved["platform_text"]["youtube"]["description"], "New YT Description")
        self.assertEqual(plan_saved["hashtags"], ["#one", "#two", "#three", "#four", "#five", "#six"])

    def test_save_plan_edits_replaces_old_hashtags_completely(self) -> None:
        run_id = _seed_run(
            self.base_dir,
            status="PENDING_APPROVAL",
            qc_passed=True,
            caption="Check out #InlineTopic today!\n\n#OldTag #RemoveMe",
            hashtags=["#OldTag", "#RemoveMe"],
        )
        run_dir = get_run_dir(run_id, base_dir=self.base_dir)
        fake_qc_result = AgentResult(
            status="ok",
            outputs={"report": str(run_dir / "qc" / "report.json")},
            summary="QC passed",
            error="",
        )

        with patch("agents.qc.agent.QCAgent.run", return_value=fake_qc_result):
            save_plan_edits(
                run_id=run_id,
                caption="Check out #InlineTopic today!\n\n#OldTag #RemoveMe",
                hashtags_text="#NewTag",
                youtube_title="Title",
                youtube_description="Desc",
                base_dir=self.base_dir,
            )

        plan_saved = json.loads((run_dir / "content" / "plan.json").read_text(encoding="utf-8"))
        self.assertEqual(plan_saved["caption"], "Check out #InlineTopic today!")
        self.assertEqual(plan_saved["hashtags"], ["#NewTag"])
        ig_caption = plan_saved["platform_text"]["instagram"]["caption"]
        self.assertEqual(ig_caption, "Check out #InlineTopic today!\n\n#NewTag")
        self.assertNotIn("#OldTag", ig_caption)
        self.assertNotIn("#RemoveMe", ig_caption)


class TestDashboardAppTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.runs_dir = Path(self._tmp.name)
        self._env_patch = patch.dict(
            os.environ,
            {
                "IG_AGENT_RUNS_DIR": str(self.runs_dir),
                "IG_AGENT_DISABLE_DOTENV": "1",
                "IG_USERNAME": "@test_creator_account",
            },
            clear=False,
        )
        self._env_patch.start()

    def tearDown(self) -> None:
        self._env_patch.stop()
        self._tmp.cleanup()

    def _collect_all_text(self, at: AppTest) -> str:
        parts = []
        for elem in (
            list(at.markdown)
            + list(at.warning)
            + list(at.error)
            + list(at.success)
            + list(at.info)
            + list(at.caption)
        ):
            if hasattr(elem, "value") and elem.value is not None:
                parts.append(str(elem.value))
        return "\n".join(parts)

    def _button_by_label(self, at: AppTest, label_substring: str):
        for btn in at.button:
            if label_substring in btn.label:
                return btn
        raise AssertionError(f"Button containing {label_substring!r} not found. Available: {[b.label for b in at.button]}")

    def _selectbox_by_label(self, at: AppTest, label_substring: str):
        for sb in at.selectbox:
            if label_substring in sb.label:
                return sb
        raise AssertionError(
            f"Selectbox containing {label_substring!r} not found. Available: {[s.label for s in at.selectbox]}"
        )

    def test_new_run_page_validation_and_google_video_cost_warning(self) -> None:
        fake_vs = {
            "video_engine": "ai_code",
            "max_clips": 5,
            "cost_per_second_usd": 0.25,
            "cost_cap_usd": 8.0,
        }
        with patch("dashboard.helpers.safe_get_video_settings", return_value=fake_vs):
            at = AppTest.from_file(APP_PATH, default_timeout=15)
            at.run()
            self.assertEqual(len(at.exception), 0)

            # Default voice is en-IN-PrabhatNeural (A7)
            text_inputs = {ti.label: ti.value for ti in at.text_input}
            self.assertEqual(text_inputs["Voice"], "en-IN-PrabhatNeural")

            # Empty topic triggers validation error
            self._button_by_label(at, "Start Run").click().run()
            self.assertEqual(len(at.exception), 0)
            self.assertTrue(any("Topic is required" in e.value for e in at.error))

            # Select google_video explicitly -> shows max cost warning mentioning 720p
            self._selectbox_by_label(at, "Video Engine Override").select("google_video").run()
            self.assertEqual(len(at.exception), 0)
            warnings = "\n".join(w.value for w in at.warning)
            self.assertIn("google_video", warnings)
            self.assertIn("$8.00", warnings)
            self.assertIn("10s", warnings)
            self.assertIn("720p", warnings)
            self.assertIn("$0.07/s", warnings)

    def test_new_run_page_start_disabled_after_launch(self) -> None:
        with patch("dashboard.helpers.safe_get_video_settings", return_value={"video_engine": "ai_code"}), \
             patch("dashboard.helpers.launch_background_worker", return_value=43210) as mock_launch:
            at = AppTest.from_file(APP_PATH, default_timeout=15)
            at.run()
            self.assertEqual(len(at.exception), 0)

            topic_input = next(ti for ti in at.text_input if ti.label == "Topic")
            topic_input.set_value("How Python async works").run()

            self._button_by_label(at, "Start Run").click().run()
            self.assertEqual(len(at.exception), 0)
            mock_launch.assert_called_once()
            self.assertTrue(self._button_by_label(at, "Start Run").disabled)
            self.assertTrue(any("43210" in s.value for s in at.success))

    def test_new_run_page_character_mode_requires_description_allows_missing_image(self) -> None:
        with patch("dashboard.helpers.safe_get_video_settings", return_value={"video_engine": "ai_code"}), \
             patch("dashboard.helpers.launch_background_worker", return_value=54321) as mock_launch:
            at = AppTest.from_file(APP_PATH, default_timeout=15)
            at.run()
            self._selectbox_by_label(at, "Input Mode").select("character — Consistent character video").run()
            self.assertEqual(len(at.exception), 0)

            all_text = self._collect_all_text(at)
            self.assertIn("optional", all_text.lower())
            self.assertIn("google_video", all_text)

            # Blank description fails validation even without image
            self._button_by_label(at, "Start Run").click().run()
            self.assertEqual(len(at.exception), 0)
            self.assertTrue(any("description is required" in e.value.lower() for e in at.error))
            mock_launch.assert_not_called()

            # Providing description without any image succeeds
            char_area = next(ta for ta in at.text_area if "Character Description" in ta.label)
            char_area.set_value("Friendly tech founder wearing glasses and a navy hoodie").run()
            self._button_by_label(at, "Start Run").click().run()
            self.assertEqual(len(at.exception), 0)
            self.assertEqual(len(at.error), 0)
            mock_launch.assert_called_once()
            self.assertTrue(self._button_by_label(at, "Start Run").disabled)

    def test_new_run_page_shows_cost_warning_when_default_is_google_video(self) -> None:
        fake_vs = {
            "video_engine": "google_video",
            "max_clips": 4,
            "cost_per_second_usd": 0.15,
            "cost_cap_usd": 10.0,
        }
        with patch("dashboard.helpers.safe_get_video_settings", return_value=fake_vs):
            at = AppTest.from_file(APP_PATH, default_timeout=15)
            at.run()
            self.assertEqual(len(at.exception), 0)
            warnings = "\n".join(w.value for w in at.warning)
            self.assertIn("google_video", warnings)
            self.assertIn("$6.00", warnings)
            self.assertIn("720p", warnings)

    def test_runs_page_pending_approval_qc_pass_and_reject_requires_reason(self) -> None:
        _seed_run(self.runs_dir, status="PENDING_APPROVAL", qc_passed=True)
        at = AppTest.from_file(APP_PATH, default_timeout=15)
        at.run()
        at.sidebar.radio[0].set_value("Runs & Approval").run()
        self.assertEqual(len(at.exception), 0)

        text = self._collect_all_text(at)
        self.assertIn("Blockers", text)
        self.assertIn("Warnings", text)
        self.assertIn("hook", text)
        self.assertIn("Start with a concrete statistic", text)
        self.assertIn("hashtags", text)
        self.assertIn("IST", text)

        # Editable metadata fields populated
        text_areas = {ta.label: ta.value for ta in at.text_area}
        text_inputs = {ti.label: ti.value for ti in at.text_input}
        self.assertEqual(text_areas["Caption (Instagram / default)"], "Build smarter workflows today!")
        self.assertEqual(text_inputs["Hashtags (space or comma separated)"], "#ai #automation #coding")
        self.assertEqual(text_inputs["YouTube Title"], "AI Agents Explained")
        self.assertEqual(text_areas["YouTube Description"], "Quick breakdown of multi-agent automation.")

        # Approve enabled when QC passed
        approve_btn = self._button_by_label(at, "Approve")
        self.assertFalse(approve_btn.disabled)

        # Reject requires non-empty reason
        self._button_by_label(at, "Reject").click().run()
        self.assertEqual(len(at.exception), 0)
        self.assertTrue(any("rejection reason" in e.value.lower() for e in at.error))

    def test_runs_page_caption_strips_trailing_hashtags(self) -> None:
        _seed_run(
            self.runs_dir,
            status="PENDING_APPROVAL",
            qc_passed=True,
            caption="Great reel about #Python!\n\n#OldTag #DropMe",
            hashtags=["#OldTag", "#DropMe"],
        )
        at = AppTest.from_file(APP_PATH, default_timeout=15)
        at.run()
        at.sidebar.radio[0].set_value("Runs & Approval").run()
        self.assertEqual(len(at.exception), 0)

        text_areas = {ta.label: ta.value for ta in at.text_area}
        self.assertEqual(text_areas["Caption (Instagram / default)"], "Great reel about #Python!")

    def test_runs_page_resume_disabled_immediately_after_launch(self) -> None:
        _seed_run(self.runs_dir, status="FAILED", qc_passed=False, worker_pid=None)
        with patch("dashboard.helpers.launch_background_worker", return_value=999999) as mock_launch:
            at = AppTest.from_file(APP_PATH, default_timeout=15)
            at.run()
            at.sidebar.radio[0].set_value("Runs & Approval").run()
            self.assertEqual(len(at.exception), 0)

            resume_btn = self._button_by_label(at, "Resume")
            self.assertFalse(resume_btn.disabled)

            resume_btn.click().run()
            self.assertEqual(len(at.exception), 0)
            mock_launch.assert_called_once()
            self.assertTrue(self._button_by_label(at, "Resume").disabled)

    def test_runs_page_approve_disabled_when_qc_failed(self) -> None:
        _seed_run(self.runs_dir, status="PENDING_APPROVAL", qc_passed=False)
        at = AppTest.from_file(APP_PATH, default_timeout=15)
        at.run()
        at.sidebar.radio[0].set_value("Runs & Approval").run()
        self.assertEqual(len(at.exception), 0)

        approve_btn = self._button_by_label(at, "Approve")
        self.assertTrue(approve_btn.disabled)

    def test_runs_page_publish_requires_second_confirmation_naming_account_and_platforms(self) -> None:
        _seed_run(
            self.runs_dir,
            status="APPROVED",
            platforms=["instagram", "youtube"],
            qc_passed=True,
        )
        at = AppTest.from_file(APP_PATH, default_timeout=15)
        at.run()
        at.sidebar.radio[0].set_value("Runs & Approval").run()
        self.assertEqual(len(at.exception), 0)

        # Click Publish (first step) -> confirmation UI appears
        self._button_by_label(at, "Publish").click().run()
        self.assertEqual(len(at.exception), 0)

        warnings = "\n".join(w.value for w in at.warning)
        self.assertIn("@test_creator_account", warnings)
        self.assertIn("instagram, youtube", warnings)

        confirm_btn = self._button_by_label(at, "Confirm Publish")
        self.assertTrue(confirm_btn.disabled)

        # Checking confirmation box enables Confirm Publish
        at.checkbox[0].check().run()
        confirm_btn = self._button_by_label(at, "Confirm Publish")
        self.assertFalse(confirm_btn.disabled)

    def test_runs_page_publish_disabled_when_publishing(self) -> None:
        _seed_run(self.runs_dir, status="PUBLISHING", qc_passed=True, worker_pid=None)
        at = AppTest.from_file(APP_PATH, default_timeout=15)
        at.run()
        at.sidebar.radio[0].set_value("Runs & Approval").run()
        self.assertEqual(len(at.exception), 0)

        warnings = "\n".join(w.value for w in at.warning)
        self.assertIn("Check Instagram first", warnings)
        self.assertTrue(self._button_by_label(at, "Resume").disabled)
        self.assertTrue(self._button_by_label(at, "Approve").disabled)
        self.assertTrue(self._button_by_label(at, "Dry-run publish").disabled)
        self.assertTrue(self._button_by_label(at, "Publish").disabled)
        # Both recovery buttons are exposed
        self._button_by_label(at, "It is on Instagram")
        self.assertTrue(self._button_by_label(at, "It is not on Instagram").disabled)

    def test_runs_page_publish_uncertain_recovery_panel(self) -> None:
        run_id = _seed_run(self.runs_dir, status="PUBLISH_UNCERTAIN", qc_passed=True)
        run_dir = get_run_dir(run_id, base_dir=self.runs_dir)

        def _fake_resolve(rid, *, is_published, permalink="", confirmed_not_live=False, reviewer="human", base_dir=None):
            meta = load_run(run_dir)
            meta["status"] = "COMPLETED" if is_published else "APPROVED"
            save_run(run_dir, meta)
            return meta

        with patch("core.pipeline.resolve_publish_uncertain", create=True, side_effect=_fake_resolve) as mock_resolve:
            at = AppTest.from_file(APP_PATH, default_timeout=15)
            at.run()
            at.sidebar.radio[0].set_value("Runs & Approval").run()
            self.assertEqual(len(at.exception), 0)

            warnings = "\n".join(w.value for w in at.warning)
            self.assertIn("Check Instagram first", warnings)
            self.assertTrue(self._button_by_label(at, "Resume").disabled)
            self.assertTrue(self._button_by_label(at, "Approve").disabled)
            self.assertTrue(self._button_by_label(at, "Dry-run publish").disabled)
            self.assertTrue(self._button_by_label(at, "Publish").disabled)

            # "It is on Instagram" requires non-empty link
            self._button_by_label(at, "It is on Instagram").click().run()
            self.assertEqual(len(at.exception), 0)
            self.assertTrue(any("permalink" in e.value.lower() for e in at.error))
            mock_resolve.assert_not_called()

            # "It is not on Instagram" requires confirmation checkbox
            not_live_btn = self._button_by_label(at, "It is not on Instagram")
            self.assertTrue(not_live_btn.disabled)
            not_live_chk = next(cb for cb in at.checkbox if "NOT live" in cb.label)
            not_live_chk.check().run()
            self.assertFalse(self._button_by_label(at, "It is not on Instagram").disabled)

            # Clicking "It is not on Instagram" calls resolve_publish_uncertain
            self._button_by_label(at, "It is not on Instagram").click().run()
            self.assertEqual(len(at.exception), 0)
            mock_resolve.assert_called_once_with(
                run_id,
                is_published=False,
                confirmed_not_live=True,
                base_dir=self.runs_dir,
            )
            # Recovery panel cleared and run is now APPROVED
            self.assertEqual(load_run(run_dir)["status"], "APPROVED")
            self.assertFalse(any("Check Instagram first" in w.value for w in at.warning))

        # Reset run to PUBLISH_UNCERTAIN and verify "It is on Instagram" passes permalink
        meta = load_run(run_dir)
        meta["status"] = "PUBLISH_UNCERTAIN"
        save_run(run_dir, meta)
        with patch("core.pipeline.resolve_publish_uncertain", create=True, side_effect=_fake_resolve) as mock_resolve:
            at2 = AppTest.from_file(APP_PATH, default_timeout=15)
            at2.run()
            at2.sidebar.radio[0].set_value("Runs & Approval").run()
            link_input = next(ti for ti in at2.text_input if "permalink" in ti.label.lower())
            link_input.set_value("https://www.instagram.com/reel/RECOVER1/").run()
            self._button_by_label(at2, "It is on Instagram").click().run()
            self.assertEqual(len(at2.exception), 0)
            mock_resolve.assert_called_once_with(
                run_id,
                is_published=True,
                permalink="https://www.instagram.com/reel/RECOVER1/",
                base_dir=self.runs_dir,
            )
            self.assertEqual(load_run(run_dir)["status"], "COMPLETED")

    def test_runs_page_shows_permalink_when_completed(self) -> None:
        _seed_run(
            self.runs_dir,
            status="COMPLETED",
            qc_passed=True,
            posting_result={
                "posts": [
                    {
                        "platform": "instagram",
                        "status": "published",
                        "platform_post_id": "ig_12345",
                        "permalink": "https://www.instagram.com/reel/ABC123/",
                        "error": None,
                    }
                ]
            },
        )
        at = AppTest.from_file(APP_PATH, default_timeout=15)
        at.run()
        at.sidebar.radio[0].set_value("Runs & Approval").run()
        self.assertEqual(len(at.exception), 0)

        text = self._collect_all_text(at)
        self.assertIn("https://www.instagram.com/reel/ABC123/", text)

    def test_runs_page_displays_per_scene_models_from_clips_json(self) -> None:
        run_id = _seed_run(self.runs_dir, status="PENDING_APPROVAL", qc_passed=True)
        run_dir = get_run_dir(run_id, base_dir=self.runs_dir)
        video_dir = run_dir / "video_gen"
        video_dir.mkdir(parents=True, exist_ok=True)
        clips_payload = {
            "engine": "ai_code",
            "cost_usd": None,
            "clips": [
                {
                    "scene_id": 1,
                    "path": "video_gen/clips/scene_1.mp4",
                    "model": "gemini-3-flash-preview",
                    "provider": "ai_code",
                    "layout_violations": ["text_overflow"],
                },
                {
                    "scene_id": 2,
                    "path": "video_gen/clips/scene_2.mp4",
                    "model": "gemini-3.5-flash",
                    "provider": "ai_code",
                    "layout_violations": [],
                },
            ],
        }
        (video_dir / "clips.json").write_text(json.dumps(clips_payload, indent=2), encoding="utf-8")

        at = AppTest.from_file(APP_PATH, default_timeout=15)
        at.run()
        at.sidebar.radio[0].set_value("Runs & Approval").run()
        self.assertEqual(len(at.exception), 0)

        text = self._collect_all_text(at)
        self.assertIn("Scene 1", text)
        self.assertIn("gemini-3-flash-preview", text)
        self.assertIn("Scene 2", text)
        self.assertIn("gemini-3.5-flash", text)
        self.assertIn("layout violations: 1", text)
        self.assertIn("cost unknown", text)

    def test_ai_settings_page_embeds_cleanly(self) -> None:
        at = AppTest.from_file(APP_PATH, default_timeout=20)
        at.run()
        at.sidebar.radio[0].set_value("AI Settings").run()
        self.assertEqual(len(at.exception), 0)
        titles = [t.value for t in at.title]
        self.assertTrue(any("AI Model & Gateway Settings" in t for t in titles))

    def test_ai_settings_plain_providers_autofill_thinking_and_social_accounts(self) -> None:
        plaintext_secret = "EAAG_SUPER_SECRET_TOKEN_XYZ_9876"
        fake_social_status = {
            "platform": "instagram",
            "configured": True,
            "account_id": "17841400999888777",
            "expires_at": "2027-02-01T00:00:00Z",
            "last4": "9876",
            "source": "saved",
            "updated_at": "2026-12-24T00:00:00Z",
            "metadata": {},
        }
        fake_eff = {
            "provider": "openai_compat",
            "model": "gpt-4o-mini",
            "base_url": "https://api.openai.com/v1",
            "api_key_env": "OPENAI_API_KEY",
            "temperature": 0.7,
            "timeout_s": 30,
            "backup": {
                "provider": "gemini",
                "model": "gemini-2.5-flash-lite",
                "api_key_env": "GEMINI_API_KEY",
                "temperature": 0.7,
                "timeout_s": 30,
            },
            "sources": {"backup": {}},
        }
        with patch("core.settings.crypto.get_master_key", return_value=b"k" * 32), \
             patch("core.settings.service.get_effective_config", return_value=fake_eff), \
             patch("core.settings.service.get_api_key_status", return_value={"status": "missing", "last4": None, "updated_at": None}), \
             patch("core.settings.service.get_social_account_status", return_value=fake_social_status), \
             patch("core.settings.service.set_social_account", return_value=fake_social_status) as mock_set_social, \
             patch("core.settings.service.get_social_account", side_effect=AssertionError("UI must never decrypt social token")):
            at = AppTest.from_file(APP_PATH, default_timeout=20)
            at.run()
            at.sidebar.radio[0].set_value("AI Settings").run()
            self.assertEqual(len(at.exception), 0)

            # Plain provider choices only (no raw openai_compat)
            prov_sb = self._selectbox_by_label(at, "Provider [")
            self.assertEqual(
                prov_sb.options,
                ["Gemini", "ChatGPT (OpenAI)", "DeepSeek", "Claude", "Groq", "Custom"],
            )
            self.assertNotIn("openai_compat", prov_sb.options)
            self.assertEqual(prov_sb.value, "ChatGPT (OpenAI)")

            # Auto-fill base URL and key env when switching to DeepSeek
            prov_sb.select("DeepSeek").run()
            self.assertEqual(len(at.exception), 0)
            ti_by_key = {ti.key: ti for ti in at.text_input}
            self.assertEqual(ti_by_key["content_p_base_url"].value, "https://api.deepseek.com/v1")
            self.assertEqual(ti_by_key["content_p_key_env"].value, "DEEPSEEK_API_KEY")

            # Auto-fill base URL and key env when switching to Claude
            self._selectbox_by_label(at, "Provider [").select("Claude").run()
            self.assertEqual(len(at.exception), 0)
            ti_by_key = {ti.key: ti for ti in at.text_input}
            self.assertEqual(ti_by_key["content_p_base_url"].value, "https://api.anthropic.com/v1")
            self.assertEqual(ti_by_key["content_p_key_env"].value, "ANTHROPIC_API_KEY")

            # Thinking level dropdown options present for primary and backup
            thinking_sb = self._selectbox_by_label(at, "Thinking Level [")
            self.assertEqual(
                thinking_sb.options,
                ["Default / unset", "minimal", "low", "medium", "high", "xhigh"],
            )
            backup_thinking_sb = self._selectbox_by_label(at, "Backup Thinking Level [")
            self.assertEqual(
                backup_thinking_sb.options,
                ["Default / unset", "minimal", "low", "medium", "high", "xhigh"],
            )

            # Test buttons and Backup section intact
            self._button_by_label(at, "Test Primary")
            self._button_by_label(at, "Test Backup")
            self._selectbox_by_label(at, "Backup Provider [")
            self._button_by_label(at, "Load")

            # Encrypted Social Accounts section shows masked status and never plaintext token
            all_text = self._collect_all_text(at)
            self.assertIn("17841400999888777", all_text)
            self.assertIn("...9876", all_text)
            self.assertNotIn(plaintext_secret, all_text)
            ti_by_key = {ti.key: ti for ti in at.text_input}
            self.assertEqual(ti_by_key["social_ig_access_token"].value, "")
            self.assertEqual(ti_by_key["social_ig_access_token"].proto.type, 1)  # password input

            # Saving Instagram account calls set_social_account
            ti_by_key["social_ig_access_token"].set_value(plaintext_secret).run()
            self._button_by_label(at, "Save Instagram Account").click().run()
            self.assertEqual(len(at.exception), 0)
            mock_set_social.assert_called_once_with(
                "instagram",
                "17841400999888777",
                plaintext_secret,
                expires_at="2027-02-01T00:00:00Z",
                user_id="local",
            )

    def test_runs_page_waiting_for_quota_shows_ist_reset_and_enables_resume(self) -> None:
        run_id = _seed_run(self.runs_dir, status="WAITING_FOR_QUOTA", qc_passed=False, worker_pid=None)
        run_dir = get_run_dir(run_id, base_dir=self.runs_dir)
        meta = load_run(run_dir)
        meta["quota_reset_at"] = "2026-12-25T08:00:00+00:00"
        meta["quota_reset_ist"] = "25 Dec 2026, 01:30 PM IST"
        save_run(run_dir, meta)

        at = AppTest.from_file(APP_PATH, default_timeout=15)
        at.run()
        at.sidebar.radio[0].set_value("Runs & Approval").run()
        self.assertEqual(len(at.exception), 0)

        warnings = "\n".join(w.value for w in at.warning)
        self.assertIn("waiting for API quota", warnings)
        self.assertIn("25 Dec 2026, 01:30 PM IST", warnings)
        self.assertFalse(self._button_by_label(at, "Resume").disabled)

        # Fallback when only quota_reset_at is present (formats in IST via format_ist_12h)
        meta.pop("quota_reset_ist", None)
        save_run(run_dir, meta)
        at2 = AppTest.from_file(APP_PATH, default_timeout=15)
        at2.run()
        at2.sidebar.radio[0].set_value("Runs & Approval").run()
        self.assertEqual(len(at2.exception), 0)
        warnings2 = "\n".join(w.value for w in at2.warning)
        self.assertIn("01:30 PM IST, 25 Dec 2026", warnings2)
        self.assertFalse(self._button_by_label(at2, "Resume").disabled)


if __name__ == "__main__":
    unittest.main()
