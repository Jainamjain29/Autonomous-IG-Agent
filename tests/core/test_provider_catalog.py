"""Unit tests for core.llm.provider_catalog."""
from __future__ import annotations

import unittest
from unittest.mock import MagicMock, patch

import requests

from core.llm.provider_catalog import (
    PROVIDER_CATALOG,
    PROVIDER_CHOICES,
    PROVIDER_LABELS,
    fetch_provider_models,
    get_provider_spec,
    normalize_storage_provider,
    resolve_provider_choice,
)
from core.settings.service import VALID_PROVIDERS


def _mock_response(status_code: int = 200, json_data=None, text: str = "") -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    resp.text = text
    if json_data is not None:
        resp.json.return_value = json_data
    return resp


class TestProviderCatalog(unittest.TestCase):
    def test_plain_choices_order_urls_and_env_names(self) -> None:
        self.assertEqual(
            PROVIDER_CHOICES,
            ("gemini", "openai", "deepseek", "claude", "groq", "custom"),
        )
        self.assertEqual(len(PROVIDER_CATALOG), 6)

        expected = {
            "gemini": ("Gemini", "https://generativelanguage.googleapis.com", "GEMINI_API_KEY", True),
            "openai": ("ChatGPT (OpenAI)", "https://api.openai.com/v1", "OPENAI_API_KEY", False),
            "deepseek": ("DeepSeek", "https://api.deepseek.com/v1", "DEEPSEEK_API_KEY", False),
            "claude": ("Claude", "https://api.anthropic.com/v1", "ANTHROPIC_API_KEY", False),
            "groq": ("Groq", "https://api.groq.com/openai/v1", "GROQ_API_KEY", False),
            "custom": ("Custom", "", "CUSTOM_API_KEY", False),
        }
        for choice_id, (label, base_url, key_env, supports_thinking) in expected.items():
            spec = get_provider_spec(choice_id)
            self.assertIsNotNone(spec)
            assert spec is not None
            self.assertEqual(PROVIDER_LABELS[choice_id], label)
            self.assertEqual(spec.label, label)
            self.assertEqual(spec.base_url, base_url)
            self.assertEqual(spec.key_env, key_env)
            self.assertEqual(spec.supports_thinking_level, supports_thinking)

        self.assertEqual(get_provider_spec("openai").token_limit_field, "max_completion_tokens")
        self.assertTrue(get_provider_spec("openai").supports_json_mode)
        self.assertTrue(get_provider_spec("deepseek").supports_json_mode)
        self.assertFalse(get_provider_spec("claude").supports_json_mode)
        self.assertTrue(get_provider_spec("groq").supports_json_mode)
        self.assertTrue(get_provider_spec("custom").supports_json_mode)

    def test_resolve_provider_choice_maps_legacy_openai_compat(self) -> None:
        self.assertEqual(resolve_provider_choice("gemini"), "gemini")
        self.assertEqual(resolve_provider_choice("openai_compat", "https://api.openai.com/v1"), "openai")
        self.assertEqual(resolve_provider_choice("openai_compat", "https://api.openai.com/v1/"), "openai")
        self.assertEqual(resolve_provider_choice("openai_compat", "https://api.deepseek.com/v1"), "deepseek")
        self.assertEqual(resolve_provider_choice("openai_compat", "https://api.groq.com/openai/v1"), "groq")
        self.assertEqual(resolve_provider_choice("openai_compat", "https://api.anthropic.com/v1"), "claude")
        self.assertEqual(resolve_provider_choice("openai_compat", "https://openrouter.ai/api/v1"), "custom")
        self.assertEqual(resolve_provider_choice("openai_compat", "http://localhost:11434/v1"), "custom")
        self.assertEqual(resolve_provider_choice("openai_compat", ""), "custom")
        self.assertEqual(resolve_provider_choice("openai_compat", None), "custom")
        self.assertEqual(resolve_provider_choice("anthropic"), "claude")
        self.assertEqual(resolve_provider_choice("fake"), "fake")
        # Query string mentioning another host must not spoof provider detection
        self.assertEqual(
            resolve_provider_choice("openai_compat", "https://my-proxy.example.com/?target=api.openai.com"),
            "custom",
        )

    def test_normalize_storage_provider_matches_valid_providers(self) -> None:
        mapping = {
            "gemini": "gemini",
            "openai": "openai_compat",
            "deepseek": "openai_compat",
            "claude": "openai_compat",
            "groq": "openai_compat",
            "custom": "openai_compat",
            "openai_compat": "openai_compat",
            "anthropic": "openai_compat",
            "fake": "fake",
        }
        for raw, expected in mapping.items():
            normalized = normalize_storage_provider(raw)
            self.assertEqual(normalized, expected)
            self.assertIn(normalized, VALID_PROVIDERS)

        with self.assertRaises(ValueError):
            normalize_storage_provider("unknown_provider")

    def test_fetch_gemini_models_paginated_uses_header_not_query_param(self) -> None:
        secret = "AIzaTestGeminiSecretKey1234567890"
        page1 = _mock_response(
            200,
            json_data={
                "models": [
                    {"name": "models/gemini-2.5-pro"},
                    {"name": "models/gemini-2.5-flash"},
                ],
                "nextPageToken": "tok_page_2",
            },
        )
        page2 = _mock_response(
            200,
            json_data={
                "models": [
                    {"name": "models/gemini-2.5-flash"},
                    {"name": "gemini-3-flash-preview"},
                ],
            },
        )
        with patch("core.llm.provider_catalog.requests.get", side_effect=[page1, page2]) as mock_get:
            models = fetch_provider_models("gemini", secret, timeout_s=10)

        self.assertEqual(models, ["gemini-2.5-flash", "gemini-2.5-pro", "gemini-3-flash-preview"])
        self.assertEqual(mock_get.call_count, 2)
        for call in mock_get.call_args_list:
            url = call.args[0]
            self.assertEqual(url, "https://generativelanguage.googleapis.com/v1beta/models")
            self.assertNotIn("key=", url)
            self.assertNotIn(secret, url)
            self.assertEqual(call.kwargs["headers"]["x-goog-api-key"], secret)
            self.assertNotIn("key", call.kwargs.get("params", {}))
        self.assertEqual(mock_get.call_args_list[1].kwargs["params"]["pageToken"], "tok_page_2")

    def test_fetch_openai_deepseek_groq_custom_models_use_bearer_header(self) -> None:
        cases = [
            ("openai", None, "https://api.openai.com/v1/models", ["gpt-4o", "gpt-4o-mini"]),
            ("deepseek", None, "https://api.deepseek.com/v1/models", ["deepseek-chat", "deepseek-reasoner"]),
            ("groq", None, "https://api.groq.com/openai/v1/models", ["llama-3.3-70b-versatile"]),
            ("custom", "https://my-host.example.com/v1/", "https://my-host.example.com/v1/models", ["my-model-1"]),
        ]
        for choice, base_url, expected_url, expected_models in cases:
            with self.subTest(choice=choice):
                secret = f"sk-{choice}-secret-value-1234567890"
                resp = _mock_response(
                    200,
                    json_data={"data": [{"id": m} for m in reversed(expected_models)] + [{"id": expected_models[0]}]},
                )
                with patch(
                    "core.llm.url_safety.socket.getaddrinfo",
                    return_value=[(2, 1, 6, "", ("93.184.216.34", 443))],
                ), patch("core.llm.provider_catalog.requests.get", return_value=resp) as mock_get:
                    result = fetch_provider_models(choice, secret, base_url=base_url, timeout_s=12)

                self.assertEqual(result, sorted(expected_models))
                mock_get.assert_called_once()
                self.assertEqual(mock_get.call_args.args[0], expected_url)
                self.assertEqual(mock_get.call_args.kwargs["headers"]["Authorization"], f"Bearer {secret}")
                self.assertNotIn(secret, mock_get.call_args.args[0])

    def test_fetch_claude_models_uses_anthropic_headers(self) -> None:
        secret = "sk-ant-test-secret-1234567890"
        resp = _mock_response(
            200,
            json_data={
                "data": [
                    {"id": "claude-sonnet-4-20250514"},
                    {"id": "claude-3-5-haiku-20241022"},
                ],
                "has_more": False,
            },
        )
        with patch("core.llm.provider_catalog.requests.get", return_value=resp) as mock_get:
            models = fetch_provider_models("claude", secret)

        self.assertEqual(models, ["claude-3-5-haiku-20241022", "claude-sonnet-4-20250514"])
        mock_get.assert_called_once()
        self.assertEqual(mock_get.call_args.args[0], "https://api.anthropic.com/v1/models")
        headers = mock_get.call_args.kwargs["headers"]
        self.assertEqual(headers["x-api-key"], secret)
        self.assertEqual(headers["anthropic-version"], "2023-06-01")

    def test_fetch_provider_models_redacts_secrets_and_handles_missing_key(self) -> None:
        with self.assertRaises(ValueError):
            fetch_provider_models("openai", "   ")

        with self.assertRaises(ValueError):
            fetch_provider_models("custom", "sk-custom-key-1234567890", base_url="")

        secret = "sk-leak-check-secret-999999999"
        err_resp = _mock_response(401, text=f"Invalid API key provided: {secret}")
        with patch("core.llm.provider_catalog.requests.get", return_value=err_resp):
            with self.assertRaises(RuntimeError) as ctx:
                fetch_provider_models("openai", secret)
        self.assertNotIn(secret, str(ctx.exception))
        self.assertIn("***REDACTED***", str(ctx.exception))

        with patch(
            "core.llm.provider_catalog.requests.get",
            side_effect=requests.ConnectionError(f"boom while sending {secret}"),
        ):
            with self.assertRaises(RuntimeError) as ctx2:
                fetch_provider_models("gemini", secret)
        self.assertNotIn(secret, str(ctx2.exception))
        self.assertIn("***REDACTED***", str(ctx2.exception))


if __name__ == "__main__":
    unittest.main()
