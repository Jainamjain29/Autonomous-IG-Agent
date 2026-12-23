"""Tests for RunSpec.video_engine, video engine settings service, and dashboard compilation."""
from __future__ import annotations

import py_compile
import tempfile
import unittest
from pathlib import Path

import core.settings as settings_pkg
from core.contracts import RunSpec
from core.settings import (
    DEFAULT_GOOGLE_VIDEO_COST_CAP_USD,
    DEFAULT_GOOGLE_VIDEO_COST_PER_SECOND_USD,
    DEFAULT_GOOGLE_VIDEO_MAX_CLIPS,
    DEFAULT_GOOGLE_VIDEO_MODEL,
    DEFAULT_GOOGLE_VIDEO_RESOLUTION,
    DEFAULT_VIDEO_ENGINE,
    NON_SECRET_FIELDS,
    VALID_GOOGLE_VIDEO_RESOLUTIONS,
    VALID_VIDEO_ENGINES,
    VIDEO_ENGINE_ALIASES,
    get_effective_config,
    get_video_settings,
    normalize_video_engine,
    save_agent_config,
    save_video_settings,
)


class TestRunSpecVideoEngine(unittest.TestCase):
    def test_default_is_none(self):
        spec = RunSpec()
        self.assertIsNone(spec.video_engine)
        self.assertIn("video_engine", spec.to_dict())
        self.assertIsNone(spec.to_dict()["video_engine"])

    def test_to_dict_and_from_dict(self):
        spec = RunSpec(mode="generate", topic="gravity", video_engine="google_video")
        data = spec.to_dict()
        self.assertEqual(data["video_engine"], "google_video")

        rebuilt = RunSpec.from_dict({**data, "unknown_ignored": 123})
        self.assertEqual(rebuilt.video_engine, "google_video")
        self.assertEqual(rebuilt.mode, "generate")
        self.assertEqual(rebuilt.topic, "gravity")

        rebuilt_default = RunSpec.from_dict({"mode": "script", "script": "hi"})
        self.assertIsNone(rebuilt_default.video_engine)


class TestVideoEngineSettings(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "video_settings.db"

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_exports_and_non_secret_fields(self):
        self.assertEqual(VALID_VIDEO_ENGINES, {"ai_code", "google_video", "placeholder"})
        self.assertEqual(VIDEO_ENGINE_ALIASES, {"claude_code": "ai_code", "veo": "google_video"})
        self.assertEqual(DEFAULT_VIDEO_ENGINE, "ai_code")
        self.assertEqual(DEFAULT_GOOGLE_VIDEO_MODEL, "gemini-omni-1.2-flash")
        self.assertEqual(DEFAULT_GOOGLE_VIDEO_RESOLUTION, "720p")
        self.assertEqual(VALID_GOOGLE_VIDEO_RESOLUTIONS, {"360p", "720p", "1080p", "4k"})
        self.assertAlmostEqual(DEFAULT_GOOGLE_VIDEO_COST_PER_SECOND_USD, 0.07)
        self.assertEqual(DEFAULT_GOOGLE_VIDEO_MAX_CLIPS, 8)
        self.assertAlmostEqual(DEFAULT_GOOGLE_VIDEO_COST_CAP_USD, 5.0)
        for field in (
            "video_engine",
            "google_video_model",
            "google_video_resolution",
            "google_video_cost_per_second_usd",
            "google_video_max_clips",
            "google_video_cost_cap_usd",
        ):
            self.assertIn(field, NON_SECRET_FIELDS)
        self.assertTrue(hasattr(settings_pkg, "normalize_video_engine"))
        self.assertTrue(hasattr(settings_pkg, "get_video_settings"))
        self.assertTrue(hasattr(settings_pkg, "save_video_settings"))

    def test_get_video_settings_defaults(self):
        vs = get_video_settings(user_id="local", db_path=self.db_path)
        self.assertEqual(vs["video_engine"], "ai_code")
        self.assertEqual(vs["google_video_model"], "gemini-omni-1.2-flash")
        self.assertEqual(vs["google_video_resolution"], "720p")
        self.assertAlmostEqual(vs["google_video_cost_per_second_usd"], 0.07)
        self.assertEqual(vs["google_video_max_clips"], 8)
        self.assertAlmostEqual(vs["google_video_cost_cap_usd"], 5.0)
        for field in (
            "video_engine",
            "google_video_model",
            "google_video_resolution",
            "google_video_cost_per_second_usd",
            "google_video_max_clips",
            "google_video_cost_cap_usd",
        ):
            self.assertEqual(vs["sources"][field], "default")

    def test_save_video_settings_preserves_llm_config(self):
        save_agent_config(
            "video_gen",
            "local",
            {
                "provider": "gemini",
                "model": "gemini-2.5-pro",
                "temperature": 0.3,
                "timeout_s": 120,
                "backup": {"provider": "gemini", "model": "gemini-2.5-flash"},
            },
            db_path=self.db_path,
        )

        saved = save_video_settings(
            {
                "video_engine": "google_video",
                "google_video_model": "  gemini-omni-custom  ",
                "google_video_resolution": " 1080P ",
                "google_video_cost_per_second_usd": 0.25,
                "google_video_max_clips": 4,
                "google_video_cost_cap_usd": 3.5,
            },
            user_id="local",
            db_path=self.db_path,
        )
        self.assertEqual(saved["video_engine"], "google_video")
        self.assertEqual(saved["google_video_model"], "gemini-omni-custom")
        self.assertEqual(saved["google_video_resolution"], "1080p")
        self.assertAlmostEqual(saved["google_video_cost_per_second_usd"], 0.25)
        self.assertEqual(saved["google_video_max_clips"], 4)
        self.assertAlmostEqual(saved["google_video_cost_cap_usd"], 3.5)
        self.assertEqual(saved["sources"]["video_engine"], "saved")
        self.assertEqual(saved["sources"]["google_video_model"], "saved")
        self.assertEqual(saved["sources"]["google_video_resolution"], "saved")

        eff = get_effective_config("video_gen", "local", db_path=self.db_path)
        self.assertEqual(eff["provider"], "gemini")
        self.assertEqual(eff["model"], "gemini-2.5-pro")
        self.assertEqual(eff["temperature"], 0.3)
        self.assertEqual(eff["timeout_s"], 120)
        self.assertEqual(eff["backup"]["model"], "gemini-2.5-flash")
        self.assertEqual(eff["video_engine"], "google_video")

        # Updating LLM config later must also preserve saved video engine settings
        save_agent_config(
            "video_gen",
            "local",
            {"provider": "gemini", "model": "gemini-2.5-flash", "temperature": 0.4},
            db_path=self.db_path,
        )
        vs_after = get_video_settings(user_id="local", db_path=self.db_path)
        self.assertEqual(vs_after["video_engine"], "google_video")
        self.assertEqual(vs_after["google_video_model"], "gemini-omni-custom")
        self.assertEqual(vs_after["google_video_resolution"], "1080p")
        self.assertEqual(vs_after["google_video_max_clips"], 4)

    def test_google_video_model_and_resolution_validation(self):
        saved = save_video_settings({"google_video_model": "   "}, user_id="local", db_path=self.db_path)
        self.assertEqual(saved["google_video_model"], "")

        with self.assertRaises(ValueError):
            save_video_settings({"google_video_model": 123}, user_id="local", db_path=self.db_path)

        for valid_res in ("360p", "720p", "1080p", "4k"):
            s = save_video_settings({"google_video_resolution": valid_res}, user_id="local", db_path=self.db_path)
            self.assertEqual(s["google_video_resolution"], valid_res)

        for bad_res in ("480p", "8k", "", 720, None):
            with self.assertRaises(ValueError):
                save_video_settings({"google_video_resolution": bad_res}, user_id="local", db_path=self.db_path)

    def test_legacy_aliases_normalize(self):
        self.assertEqual(normalize_video_engine("claude_code"), "ai_code")
        self.assertEqual(normalize_video_engine("  Claude_Code  "), "ai_code")
        self.assertEqual(normalize_video_engine("veo"), "google_video")
        self.assertEqual(normalize_video_engine("  VEO  "), "google_video")
        self.assertEqual(normalize_video_engine("AI_CODE"), "ai_code")
        self.assertEqual(normalize_video_engine("google_video"), "google_video")
        self.assertEqual(normalize_video_engine("placeholder"), "placeholder")

        saved_cc = save_video_settings({"video_engine": "claude_code"}, user_id="local", db_path=self.db_path)
        self.assertEqual(saved_cc["video_engine"], "ai_code")

        saved_legacy = save_video_settings({"video_engine": "veo"}, user_id="local", db_path=self.db_path)
        self.assertEqual(saved_legacy["video_engine"], "google_video")

        save_agent_config(
            "video_gen",
            "local",
            {"provider": "gemini", "model": "gemini-2.5-flash", "video_engine": "veo"},
            db_path=self.db_path,
        )
        eff = get_effective_config("video_gen", "local", db_path=self.db_path)
        self.assertEqual(eff["video_engine"], "google_video")

    def test_flow_and_unknown_engines_rejected(self):
        for bad in ("flow", "FLOW", " flow ", "unknown_engine", "", 123):
            with self.assertRaises(ValueError):
                normalize_video_engine(bad)  # type: ignore[arg-type]

        for bad in ("flow", "unknown_engine"):
            with self.assertRaises(ValueError):
                save_video_settings({"video_engine": bad}, user_id="local", db_path=self.db_path)
            with self.assertRaises(ValueError):
                save_agent_config(
                    "video_gen",
                    "local",
                    {"provider": "gemini", "model": "gemini-2.5-flash", "video_engine": bad},
                    db_path=self.db_path,
                )

    def test_invalid_caps_rejected(self):
        for bad_clips in (0, -1, 1.5, True, "abc"):
            with self.assertRaises(ValueError):
                save_video_settings({"google_video_max_clips": bad_clips}, user_id="local", db_path=self.db_path)

        for bad_cost in (-0.01, -5, float("nan"), float("inf"), True, "nope"):
            with self.assertRaises(ValueError):
                save_video_settings({"google_video_cost_cap_usd": bad_cost}, user_id="local", db_path=self.db_path)
            with self.assertRaises(ValueError):
                save_video_settings(
                    {"google_video_cost_per_second_usd": bad_cost},
                    user_id="local",
                    db_path=self.db_path,
                )

        # Boundary values 1 clip and 0.0 cost are valid
        saved = save_video_settings(
            {
                "google_video_max_clips": 1,
                "google_video_cost_cap_usd": 0.0,
                "google_video_cost_per_second_usd": 0.0,
            },
            user_id="local",
            db_path=self.db_path,
        )
        self.assertEqual(saved["google_video_max_clips"], 1)
        self.assertEqual(saved["google_video_cost_cap_usd"], 0.0)
        self.assertEqual(saved["google_video_cost_per_second_usd"], 0.0)


class TestDashboardCompiles(unittest.TestCase):
    def test_ai_settings_py_compiles(self):
        path = Path(__file__).resolve().parents[2] / "dashboard" / "ai_settings.py"
        py_compile.compile(str(path), doraise=True)


if __name__ == "__main__":
    unittest.main()
