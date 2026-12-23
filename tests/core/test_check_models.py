"""Unit tests for core.llm.check_models (mocked HTTP, no network or keys)."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

from core.llm.check_models import check_models, list_available_gemini_models


class TestCheckModels(unittest.TestCase):
    @mock.patch("core.llm.check_models.requests.get")
    def test_uses_header_not_query_key_and_handles_pagination(self, mock_get):
        r1 = mock.Mock(status_code=200)
        r1.json.return_value = {
            "models": [{"name": "models/gemini-2.5-flash"}],
            "nextPageToken": "tok2",
        }
        r2 = mock.Mock(status_code=200)
        r2.json.return_value = {
            "models": [{"name": "models/gemini-omni-1.2-flash"}],
        }
        mock_get.side_effect = [r1, r2]

        models = list_available_gemini_models("secret-key-xyz")
        self.assertEqual(models, ["gemini-2.5-flash", "gemini-omni-1.2-flash"])

        for call in mock_get.call_args_list:
            args, kwargs = call
            self.assertNotIn("secret-key-xyz", args[0])
            self.assertEqual(kwargs["headers"]["x-goog-api-key"], "secret-key-xyz")
            self.assertNotIn("key", kwargs.get("params", {}))

    @mock.patch("core.llm.check_models.list_available_gemini_models")
    def test_reports_found_missing_and_skips_non_gemini(self, mock_list):
        mock_list.return_value = ["gemini-2.5-flash"]
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = Path(tmpdir) / "agents.yaml"
            cfg_path.write_text(
                yaml.safe_dump({
                    "defaults": {
                        "provider": "gemini",
                        "model": "gemini-2.5-flash",
                        "backup": {"provider": "gemini", "model": "gemini-2.5-flash-lite"},
                    },
                    "agents": {
                        "video_gen": {
                            "provider": "openai_compat",
                            "model": "claude-opus-5-5",
                            "backup": {"provider": "gemini", "model": "gemini-2.5-flash"},
                        }
                    },
                }),
                encoding="utf-8",
            )
            report = check_models(api_key="dummy-key", config_path=cfg_path)
            self.assertEqual(report["missing_count"], 1)
            by_key = {(c["scope"], c["tier"]): c["status"] for c in report["checks"]}
            self.assertEqual(by_key[("defaults", "primary")], "ok")
            self.assertEqual(by_key[("defaults", "backup")], "missing")
            self.assertEqual(by_key[("video_gen", "primary")], "skipped_non_gemini")
            self.assertEqual(by_key[("video_gen", "backup")], "ok")


if __name__ == "__main__":
    unittest.main()
