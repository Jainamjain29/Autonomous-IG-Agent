"""Tests for core.llm gateway with fake provider."""
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

repo_root = str(Path(__file__).resolve().parents[2])
if repo_root not in sys.path:
    sys.path.insert(0, repo_root)

from core.llm.gateway import complete, LLMResponse
from core.llm.providers import LLMError
from core.testing import FakeLLM


class TestLLMGateway(unittest.TestCase):
    def setUp(self):
        FakeLLM.reset()
        self.tmp_dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db_path = Path(self.tmp_dir.name) / "test_core.db"

    def tearDown(self):
        self.tmp_dir.cleanup()

    def test_json_validation_and_schema_success(self):
        """Test successful JSON parsing and schema validation."""
        fake = FakeLLM.get_instance()
        fake.set_response("content", {"title": "AI in 2026", "hook": "Listen up!"})

        schema = {
            "type": "object",
            "required": ["title", "hook"],
        }
        resp = complete(
            agent="content",
            messages=[{"role": "user", "content": "Generate a title"}],
            json_schema=schema,
            provider="fake",
            model="fake-model",
            db_path=self.db_path,
        )

        self.assertIsInstance(resp, LLMResponse)
        self.assertEqual(resp.data["title"], "AI in 2026")
        self.assertEqual(resp.data["hook"], "Listen up!")
        self.assertFalse(resp.backup_used)

    def test_repair_retry_on_invalid_json(self):
        """Test that invalid JSON triggers one repair retry and succeeds if repaired."""
        fake = FakeLLM.get_instance()
        # First call returns malformed JSON, second (repair) returns valid schema JSON
        calls = 0

        def custom_call(agent, model, messages, expect_json=False):
            nonlocal calls
            calls += 1
            if calls == 1:
                return "Not valid json at all", 10, 10
            return json.dumps({"title": "Repaired Title", "hook": "Repaired Hook"}), 15, 15

        fake.call = custom_call

        schema = {"type": "object", "required": ["title", "hook"]}
        resp = complete(
            agent="content",
            messages=[{"role": "user", "content": "Make plan"}],
            json_schema=schema,
            provider="fake",
            model="fake-model",
            db_path=self.db_path,
        )

        self.assertEqual(calls, 2)
        self.assertEqual(resp.data["title"], "Repaired Title")

    def test_repair_retry_failure_raises_clear_error(self):
        """Test that if repair also fails, a clear LLMError is raised."""
        fake = FakeLLM.get_instance()
        fake.set_response("content", "Still not json")

        schema = {"type": "object", "required": ["title"]}
        with self.assertRaises(LLMError) as ctx:
            complete(
                agent="content",
                messages=[{"role": "user", "content": "Make plan"}],
                json_schema=schema,
                provider="fake",
                model="fake-model",
                db_path=self.db_path,
            )
        self.assertIn("JSON validation failed after repair retry", str(ctx.exception))

    def test_transient_retry_and_backup_fallback(self):
        """Test retry on transient errors and fallback to backup model when primary fails."""
        fake = FakeLLM.get_instance()
        # Simulate primary failing continuously, backup succeeding
        def fail_on_primary(agent, model, messages, expect_json=False):
            from core.llm.providers import RetryableLLMError
            if model == "primary-model":
                raise RetryableLLMError("Primary server timeout")
            return "Success from backup", 10, 10

        fake.call = fail_on_primary

        resp = complete(
            agent="video_gen",
            messages=[{"role": "user", "content": "generate"}],
            provider="fake",
            model="primary-model",
            backup={"provider": "fake", "model": "backup-model"},
            db_path=self.db_path,
        )

        self.assertTrue(resp.backup_used)
        self.assertEqual(resp.model, "backup-model")
        self.assertEqual(resp.text, "Success from backup")

    def test_usage_row_written_and_no_prompts_stored(self):
        """Verify that usage metadata is logged in SQLite and prompt/response text is NEVER stored."""
        secret_prompt = "TOP_SECRET_PROMPT_KEY_12345"
        secret_reply = "TOP_SECRET_REPLY_DATA_67890"

        fake = FakeLLM.get_instance()
        fake.set_response("qc", secret_reply)

        complete(
            agent="qc",
            messages=[{"role": "user", "content": secret_prompt}],
            provider="fake",
            model="fake-model",
            run_id="run_test_privacy",
            db_path=self.db_path,
        )

        # Inspect database contents
        conn = sqlite3.connect(self.db_path)
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM llm_calls")
            rows = cursor.fetchall()
            col_names = [desc[0] for desc in cursor.description]

            self.assertEqual(len(rows), 1)
            row_dict = dict(zip(col_names, rows[0]))

            self.assertEqual(row_dict["agent"], "qc")
            self.assertEqual(row_dict["model"], "fake-model")
            self.assertEqual(row_dict["run_id"], "run_test_privacy")
            self.assertEqual(row_dict["success"], 1)

            # Strict Privacy Check: ensure no column contains prompt or response text
            for val in row_dict.values():
                val_str = str(val)
                self.assertNotIn(secret_prompt, val_str)
                self.assertNotIn(secret_reply, val_str)
        finally:
            conn.close()

    def test_json_parsing_strips_markdown_fences_and_extracts_json_object(self):
        """Gateway extracts and parses JSON even when response_format is ignored and fences/preludes exist."""
        from core.llm.gateway import _extract_and_parse_json

        # Test markdown code fences with ```json
        fenced = "Here is the result:\n```json\n{\"html\": \"<h1>Hello</h1>\"}\n```\nHope that helps!"
        res1 = _extract_and_parse_json(fenced)
        self.assertEqual(res1, {"html": "<h1>Hello</h1>"})

        # Test bare fences without language tag
        bare_fence = "```\n{\"status\": \"ok\", \"count\": 42}\n```"
        res2 = _extract_and_parse_json(bare_fence)
        self.assertEqual(res2, {"status": "ok", "count": 42})

        # Test conversational prelude without fences
        conversational = "Certainly! Here is your requested JSON object: {\"color\": \"blue\"}. Have a great day!"
        res3 = _extract_and_parse_json(conversational)
        self.assertEqual(res3, {"color": "blue"})

    def test_gemini_header_auth_no_url_key_and_redaction_on_connection_error(self):
        """Item 3: Gemini uses x-goog-api-key header, no ?key= in URL, and redacts secrets in errors & DB."""
        from unittest import mock
        import requests
        from core.llm.providers import _call_gemini_rest, redact_secrets

        fake_key = "AQ.FakeSecretKey1234567890abcdef"
        leaked_url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-3-flash-preview:generateContent?key={fake_key}"
        conn_err = requests.exceptions.ConnectionError(f"Failed to connect to {leaked_url} using {fake_key}")

        # Direct _call_gemini_rest test
        with mock.patch("core.llm.providers.requests.post", side_effect=conn_err) as mock_post:
            with self.assertRaises(LLMError) as ctx:
                _call_gemini_rest(
                    model="gemini-3-flash-preview",
                    messages=[{"role": "user", "content": "hi"}],
                    api_key=fake_key,
                )

            called_args, called_kwargs = mock_post.call_args
            called_url = called_args[0]
            self.assertNotIn("key=", called_url)
            self.assertNotIn(fake_key, called_url)
            self.assertEqual(called_kwargs["headers"]["x-goog-api-key"], fake_key)
            self.assertNotIn(fake_key, str(ctx.exception))
            self.assertIn("***REDACTED***", str(ctx.exception))

        # Full gateway test: verify raised error AND DB error row contain no trace of fake_key
        with mock.patch("core.llm.providers.requests.post", side_effect=conn_err), \
             mock.patch("core.llm.gateway.time.sleep"):
            with self.assertRaises(LLMError) as gw_ctx:
                complete(
                    agent="video_gen",
                    messages=[{"role": "user", "content": "hi"}],
                    provider="gemini",
                    model="gemini-3-flash-preview",
                    api_key=fake_key,
                    backup={"provider": "gemini", "model": "gemini-3.5-flash"},
                    db_path=self.db_path,
                )
        self.assertNotIn(fake_key, str(gw_ctx.exception))

        conn = sqlite3.connect(self.db_path)
        try:
            row = conn.execute("SELECT success, error FROM llm_calls ORDER BY id DESC LIMIT 1").fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(row[0], 0)
            self.assertIsNotNone(row[1])
            self.assertNotIn(fake_key, row[1])
        finally:
            conn.close()

        # Verify pattern redaction helper for common key formats
        sample = (
            "a=AIzaSyDummyGoogleApiKey123456789012345 "
            "b=sk-DummyOpenAISecretKey123456789012345 "
            "c=https://example.com/api?key=my_inline_secret&foo=1"
        )
        redacted = redact_secrets(sample)
        self.assertNotIn("AIzaSyDummyGoogleApiKey123456789012345", redacted)
        self.assertNotIn("sk-DummyOpenAISecretKey123456789012345", redacted)
        self.assertNotIn("my_inline_secret", redacted)

    def test_gemini_thinking_tokens_counted_as_output(self):
        """Item 4: thoughtsTokenCount is added to candidatesTokenCount in tokens_out."""
        from unittest import mock
        from core.llm.providers import _call_gemini_rest

        fake_resp = mock.Mock(status_code=200)
        fake_resp.json.return_value = {
            "candidates": [{"content": {"parts": [{"text": "OK"}]}}],
            "usageMetadata": {
                "promptTokenCount": 120,
                "candidatesTokenCount": 30,
                "thoughtsTokenCount": 450,
            },
        }
        with mock.patch("core.llm.providers.requests.post", return_value=fake_resp) as mock_post:
            text, tokens_in, tokens_out = _call_gemini_rest(
                model="gemini-3-flash-preview",
                messages=[{"role": "user", "content": "hi"}],
                api_key="test-key-xyz",
            )
            self.assertNotIn("key=", mock_post.call_args[0][0])
            self.assertEqual(mock_post.call_args[1]["headers"]["x-goog-api-key"], "test-key-xyz")
        self.assertEqual(text, "OK")
        self.assertEqual(tokens_in, 120)
        self.assertEqual(tokens_out, 480)

    def test_real_model_pricing_and_unknown_model_format(self):
        """Item 4: Real prices for Gemini models; unknown model returns None and 'cost unknown'."""
        from core.llm import pricing

        # Reset cache so we always read current config/model_prices.yaml
        pricing._PRICES_CACHE = None

        # 1M input + 1M output = input_per_m + output_per_m
        self.assertAlmostEqual(pricing.calculate_cost_usd("gemini-3-flash-preview", 1_000_000, 1_000_000), 3.50)
        self.assertAlmostEqual(pricing.calculate_cost_usd("gemini-2.5-flash", 1_000_000, 1_000_000), 2.80)
        self.assertAlmostEqual(pricing.calculate_cost_usd("gemini-3.5-flash-lite", 1_000_000, 1_000_000), 2.80)
        self.assertAlmostEqual(pricing.calculate_cost_usd("gemini-3.5-flash", 1_000_000, 1_000_000), 4.50)
        self.assertAlmostEqual(pricing.calculate_cost_usd("gemini-2.5-flash-lite", 1_000_000, 1_000_000), 0.50)

        # Prefixed model name normalizes cleanly
        self.assertAlmostEqual(pricing.calculate_cost_usd("models/gemini-3-flash-preview", 1_000_000, 0), 0.50)

        # Unknown model returns None (no silent fallback) and formats cleanly
        self.assertIsNone(pricing.calculate_cost_usd("totally-unknown-model-999", 500, 500))
        self.assertIsNone(pricing.calculate_cost_usd("gemini-3.5-flash-custom-variant", 500, 500))
        self.assertEqual(pricing.format_cost_usd(None), "cost unknown")
        self.assertEqual(pricing.format_cost_usd(0.001234), "$0.001234")

    def test_db_supports_null_cost_and_migrates_legacy_not_null_table(self):
        """Item 4: llm_calls supports NULL cost_usd and migrates legacy NOT NULL tables preserving rows."""
        from core.llm.db import init_core_db, log_llm_call

        # Create a legacy DB table with cost_usd REAL NOT NULL and no user_id
        legacy_db = Path(self.tmp_dir.name) / "legacy_core.db"
        conn = sqlite3.connect(legacy_db)
        try:
            with conn:
                conn.execute("""
                    CREATE TABLE llm_calls (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        ts TEXT NOT NULL,
                        run_id TEXT,
                        agent TEXT NOT NULL,
                        provider TEXT NOT NULL,
                        model TEXT NOT NULL,
                        tokens_in INTEGER NOT NULL,
                        tokens_out INTEGER NOT NULL,
                        cost_usd REAL NOT NULL,
                        latency_ms INTEGER NOT NULL,
                        success INTEGER NOT NULL,
                        backup_used INTEGER NOT NULL,
                        error TEXT
                    )
                """)
                conn.execute("""
                    INSERT INTO llm_calls (
                        ts, run_id, agent, provider, model, tokens_in, tokens_out,
                        cost_usd, latency_ms, success, backup_used, error
                    ) VALUES ('2026-12-01T00:00:00+00:00', 'r1', 'content', 'gemini', 'gemini-2.5-flash', 10, 20, 0.0001, 100, 1, 0, NULL)
                """)
        finally:
            conn.close()

        init_core_db(legacy_db)
        log_llm_call(
            agent="video_gen",
            provider="gemini",
            model="unknown-model-xyz",
            tokens_in=50,
            tokens_out=100,
            cost_usd=None,
            latency_ms=250,
            success=True,
            db_path=legacy_db,
        )

        conn = sqlite3.connect(legacy_db)
        try:
            info = conn.execute("PRAGMA table_info(llm_calls)").fetchall()
            cost_col = next(r for r in info if r[1] == "cost_usd")
            self.assertEqual(cost_col[3], 0)  # notnull == 0

            rows = conn.execute("SELECT model, cost_usd, user_id FROM llm_calls ORDER BY id").fetchall()
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0], ("gemini-2.5-flash", 0.0001, "local"))
            self.assertEqual(rows[1], ("unknown-model-xyz", None, "local"))
        finally:
            conn.close()

    def test_429_parse_retry_after_variants_and_gateway_retry_once(self):
        """Item 5: Parse Retry-After / retryDelay / text delay; retry primary once before backup fallback."""
        from unittest import mock
        from core.llm.providers import LLMRateLimitError, _call_gemini_rest, parse_retry_after_seconds

        # 1. Parsing variants
        self.assertEqual(parse_retry_after_seconds(resp_headers={"Retry-After": "12"}), 12.0)
        self.assertEqual(
            parse_retry_after_seconds(
                resp_text=json.dumps({"error": {"details": [{"retryDelay": "4.5s"}]}})
            ),
            4.5,
        )
        self.assertEqual(
            parse_retry_after_seconds(
                resp_text="Quota exceeded. Please retry in 12.3s."
            ),
            12.3,
        )
        self.assertIsNone(parse_retry_after_seconds(resp_text="Rate limited with no hint"))

        # 2. _call_gemini_rest raises LLMRateLimitError (subclass of LLMError) with parsed delay
        resp_429 = mock.Mock(status_code=429, headers={"Retry-After": "7"})
        resp_429.text = '{"error": {"message": "Too many requests"}}'
        with mock.patch("core.llm.providers.requests.post", return_value=resp_429):
            with self.assertRaises(LLMRateLimitError) as ctx:
                _call_gemini_rest(
                    model="gemini-3-flash-preview",
                    messages=[{"role": "user", "content": "hi"}],
                    api_key="test-key-429",
                )
        self.assertIsInstance(ctx.exception, LLMError)
        self.assertEqual(ctx.exception.retry_after_s, 7.0)

        # 3. Gateway: primary hits 429 once, sleeps suggested delay, retries primary and succeeds
        calls = []

        def primary_recovers(**kwargs):
            calls.append(kwargs["model"])
            if len(calls) == 1:
                raise LLMRateLimitError("rate limited", retry_after_s=12.0)
            return "recovered on primary", 10, 20

        with mock.patch("core.llm.gateway.execute_provider_call", side_effect=primary_recovers), \
             mock.patch("core.llm.gateway.time.sleep") as mock_sleep:
            resp = complete(
                agent="video_gen",
                messages=[{"role": "user", "content": "go"}],
                provider="gemini",
                model="gemini-3-flash-preview",
                backup={"provider": "gemini", "model": "gemini-3.5-flash"},
                db_path=self.db_path,
            )

        self.assertFalse(resp.backup_used)
        self.assertEqual(resp.model, "gemini-3-flash-preview")
        self.assertEqual(calls, ["gemini-3-flash-preview", "gemini-3-flash-preview"])
        mock_sleep.assert_called_once_with(12.0)

        # 4. Gateway: primary hits 429 twice -> sleeps once (clamped to 60s), retries once, falls back to backup
        calls.clear()

        def primary_always_429(**kwargs):
            calls.append(kwargs["model"])
            if kwargs["model"] == "gemini-3-flash-preview":
                raise LLMRateLimitError("rate limited", retry_after_s=999.0)
            return "success on backup", 15, 25

        with mock.patch("core.llm.gateway.execute_provider_call", side_effect=primary_always_429), \
             mock.patch("core.llm.gateway.time.sleep") as mock_sleep:
            resp2 = complete(
                agent="video_gen",
                messages=[{"role": "user", "content": "go"}],
                provider="gemini",
                model="gemini-3-flash-preview",
                backup={"provider": "gemini", "model": "gemini-3.5-flash"},
                db_path=self.db_path,
            )

        self.assertTrue(resp2.backup_used)
        self.assertEqual(resp2.model, "gemini-3.5-flash")
        self.assertEqual(calls, ["gemini-3-flash-preview", "gemini-3-flash-preview", "gemini-3.5-flash"])
        mock_sleep.assert_called_once_with(60.0)

        # 5. Gateway: missing retry_after_s uses default 2.0s
        calls.clear()

        def primary_no_hint(**kwargs):
            calls.append(kwargs["model"])
            if len(calls) == 1:
                raise LLMRateLimitError("rate limited", retry_after_s=None)
            return "ok", 1, 1

        with mock.patch("core.llm.gateway.execute_provider_call", side_effect=primary_no_hint), \
             mock.patch("core.llm.gateway.time.sleep") as mock_sleep:
            resp3 = complete(
                agent="video_gen",
                messages=[{"role": "user", "content": "go"}],
                provider="gemini",
                model="gemini-3-flash-preview",
                backup={"provider": "gemini", "model": "gemini-3.5-flash"},
                db_path=self.db_path,
            )
        self.assertFalse(resp3.backup_used)
        mock_sleep.assert_called_once_with(2.0)

    def test_agents_yaml_video_gen_models(self):
        """Item 5: config/agents.yaml sets video_gen primary/backup models accurately."""
        import yaml

        cfg_path = Path(repo_root) / "config" / "agents.yaml"
        cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
        vg = cfg["agents"]["video_gen"]
        self.assertEqual(vg["model"], "gemini-3-flash-preview")
        self.assertEqual(vg["backup"]["model"], "gemini-3.5-flash")


if __name__ == "__main__":
    unittest.main()
