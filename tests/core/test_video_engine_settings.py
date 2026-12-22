"""Tests for RunSpec.video_engine, video engine settings service, and dashboard compilation."""
from __future__ import annotations

import py_compile
import tempfile
import unittest
from pathlib import Path

import core.settings as settings_pkg
from core.contracts import RunSpec
from core.settings import (
    DEFAULT_VEO_COST_CAP_USD,
    DEFAULT_VEO_COST_PER_CLIP_USD,
    DEFAULT_VEO_MAX_CLIPS,
    DEFAULT_VIDEO_ENGINE,
    NON_SECRET_FIELDS,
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
        spec = RunSpec(mode="generate", topic="gravity", video_engine="veo")
        data = spec.to_dict()
        self.assertEqual(data["video_engine"], "veo")

        rebuilt = RunSpec.from_dict({**data, "unknown_ignored": 123})
        self.assertEqual(rebuilt.video_engine, "veo")
        self.assertEqual(rebuilt.mode, "generate")
        self.assertEqual(rebuilt.topic, "gravity")

        # Missing field defaults to None
        rebuilt_default = RunSpec.from_dict({"mode": "script", "script": "hi"})
        self.assertIsNone(rebuilt_default.video_engine)


class TestVideoEngineSettings(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "video_settings.db"

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_exports_and_non_secret_fields(self):
        self.assertEqual(VALID_VIDEO_ENGINES, {"ai_code", "veo", "placeholder"})
        self.assertEqual(VIDEO_ENGINE_ALIASES, {"claude_code": "ai_code"})
        self.assertEqual(DEFAULT_VIDEO_ENGINE, "ai_code")
        self.assertEqual(DEFAULT_VEO_MAX_CLIPS, 5)
        self.assertEqual(DEFAULT_VEO_COST_CAP_USD, 5.0)
        self.assertEqual(DEFAULT_VEO_COST_PER_CLIP_USD, 0.75)
        for field in (
            "video_engine",
            "veo_model",
            "veo_max_clips",
            "veo_cost_cap_usd",
            "veo_cost_per_clip_usd",
        ):
            self.assertIn(field, NON_SECRET_FIELDS)
        self.assertTrue(hasattr(settings_pkg, "normalize_video_engine"))
        self.assertTrue(hasattr(settings_pkg, "get_video_settings"))
        self.assertTrue(hasattr(settings_pkg, "save_video_settings"))

    def test_get_video_settings_defaults(self):
        vs = get_video_settings(user_id="local", db_path=self.db_path)
        self.assertEqual(vs["video_engine"], "ai_code")
        self.assertEqual(vs["veo_model"], "")
        self.assertEqual(vs["veo_max_clips"], 5)
        self.assertEqual(vs["veo_cost_cap_usd"], 5.0)
        self.assertEqual(vs["veo_cost_per_clip_usd"], 0.75)
        self.assertEqual(vs["sources"]["video_engine"], "default")
        self.assertEqual(vs["sources"]["veo_model"], "default")
        self.assertEqual(vs["sources"]["veo_max_clips"], "default")
        self.assertEqual(vs["sources"]["veo_cost_cap_usd"], "default")
        self.assertEqual(vs["sources"]["veo_cost_per_clip_usd"], "default")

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
                "video_engine": "veo",
                "veo_model": "  my-veo-model-id  ",
                "veo_max_clips": 3,
                "veo_cost_cap_usd": 2.5,
                "veo_cost_per_clip_usd": 0.5,
            },
            user_id="local",
            db_path=self.db_path,
        )
        self.assertEqual(saved["video_engine"], "veo")
        self.assertEqual(saved["veo_model"], "my-veo-model-id")
        self.assertEqual(saved["veo_max_clips"], 3)
        self.assertEqual(saved["veo_cost_cap_usd"], 2.5)
        self.assertEqual(saved["veo_cost_per_clip_usd"], 0.5)
        self.assertEqual(saved["sources"]["video_engine"], "saved")
        self.assertEqual(saved["sources"]["veo_model"], "saved")

        eff = get_effective_config("video_gen", "local", db_path=self.db_path)
        self.assertEqual(eff["provider"], "gemini")
        self.assertEqual(eff["model"], "gemini-2.5-pro")
        self.assertEqual(eff["temperature"], 0.3)
        self.assertEqual(eff["timeout_s"], 120)
        self.assertEqual(eff["backup"]["model"], "gemini-2.5-flash")
        self.assertEqual(eff["video_engine"], "veo")

        # Updating LLM config later must also preserve saved video engine settings
        save_agent_config(
            "video_gen",
            "local",
            {"provider": "gemini", "model": "gemini-2.5-flash", "temperature": 0.4},
            db_path=self.db_path,
        )
        vs_after = get_video_settings(user_id="local", db_path=self.db_path)
        self.assertEqual(vs_after["video_engine"], "veo")
        self.assertEqual(vs_after["veo_model"], "my-veo-model-id")
        self.assertEqual(vs_after["veo_max_clips"], 3)

    def test_veo_model_empty_string_allowed(self):
        saved = save_video_settings({"veo_model": "   "}, user_id="local", db_path=self.db_path)
        self.assertEqual(saved["veo_model"], "")

        with self.assertRaises(ValueError):
            save_video_settings({"veo_model": 123}, user_id="local", db_path=self.db_path)

    def test_claude_code_alias_normalizes_to_ai_code(self):
        self.assertEqual(normalize_video_engine("claude_code"), "ai_code")
        self.assertEqual(normalize_video_engine("  Claude_Code  "), "ai_code")
        self.assertEqual(normalize_video_engine("AI_CODE"), "ai_code")
        self.assertEqual(normalize_video_engine("veo"), "veo")
        self.assertEqual(normalize_video_engine("placeholder"), "placeholder")

        saved = save_video_settings({"video_engine": "claude_code"}, user_id="local", db_path=self.db_path)
        self.assertEqual(saved["video_engine"], "ai_code")

        save_agent_config(
            "video_gen",
            "local",
            {"provider": "gemini", "model": "gemini-2.5-flash", "video_engine": "claude_code"},
            db_path=self.db_path,
        )
        eff = get_effective_config("video_gen", "local", db_path=self.db_path)
        self.assertEqual(eff["video_engine"], "ai_code")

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
                save_video_settings({"veo_max_clips": bad_clips}, user_id="local", db_path=self.db_path)

        for bad_cost in (-0.01, -5, float("nan"), float("inf"), True, "nope"):
            with self.assertRaises(ValueError):
                save_video_settings({"veo_cost_cap_usd": bad_cost}, user_id="local", db_path=self.db_path)
            with self.assertRaises(ValueError):
                save_video_settings({"veo_cost_per_clip_usd": bad_cost}, user_id="local", db_path=self.db_path)

        # Boundary values 1 clip and 0.0 cost are valid
        saved = save_video_settings(
            {"veo_max_clips": 1, "veo_cost_cap_usd": 0.0, "veo_cost_per_clip_usd": 0.0},
            user_id="local",
            db_path=self.db_path,
        )
        self.assertEqual(saved["veo_max_clips"], 1)
        self.assertEqual(saved["veo_cost_cap_usd"], 0.0)
        self.assertEqual(saved["veo_cost_per_clip_usd"], 0.0)


class TestDashboardCompiles(unittest.TestCase):
    def test_ai_settings_py_compiles(self):
        path = Path(__file__).resolve().parents[2] / "dashboard" / "ai_settings.py"
        py_compile.compile(str(path), doraise=True)


if __name__ == "__main__":
    unittest.main()
