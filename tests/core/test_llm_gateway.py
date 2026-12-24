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

        # 4. Gateway: primary hits 429 with retry_after_s == 60.0 -> sleeps once (60s), retries once, falls back to backup
        calls.clear()

        def primary_always_429_60s(**kwargs):
            calls.append(kwargs["model"])
            if kwargs["model"] == "gemini-3-flash-preview":
                raise LLMRateLimitError("rate limited", retry_after_s=60.0)
            return "success on backup", 15, 25

        with mock.patch("core.llm.gateway.execute_provider_call", side_effect=primary_always_429_60s), \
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
        """Item 2 & 5: config/agents.yaml sets video_gen models, thinking_level=low, and max_tokens=32000."""
        import yaml

        cfg_path = Path(repo_root) / "config" / "agents.yaml"
        cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
        vg = cfg["agents"]["video_gen"]
        self.assertEqual(vg["model"], "gemini-3-flash-preview")
        self.assertEqual(vg["thinking_level"], "low")
        self.assertEqual(vg["max_tokens"], 32000)
        self.assertEqual(vg["backup"]["model"], "gemini-3.5-flash")
        self.assertEqual(vg["backup"]["thinking_level"], "low")
        self.assertEqual(vg["backup"]["max_tokens"], 32000)

    def test_daily_quota_and_long_retry_429_no_sleep_backup_and_quota_exhausted(self):
        """Prompt 4 Item 1: Daily/long 429 skips sleep/retry, tries backup once, and raises LLMQuotaExhaustedError."""
        from datetime import datetime, timezone
        from unittest import mock
        from core.llm.providers import (
            LLMQuotaExhaustedError,
            LLMRateLimitError,
            format_reset_ist,
            is_daily_quota_error,
        )

        # Detection helper checks
        self.assertTrue(is_daily_quota_error(429, "Quota exceeded: GenerateRequestsPerDayPerProjectPerModel"))
        self.assertTrue(is_daily_quota_error(429, "free_tier_requests limit reached"))
        self.assertTrue(is_daily_quota_error(429, "You exceeded your daily quota for this API"))
        self.assertTrue(is_daily_quota_error(429, "Limit reached: requests per day"))
        self.assertTrue(is_daily_quota_error(429, "", {"error": {"code": "insufficient_quota"}}))
        self.assertFalse(is_daily_quota_error(429, "Rate limit exceeded: requests per minute"))
        self.assertFalse(is_daily_quota_error(500, "PerDay error on 500"))

        # IST reset formatting check
        now_utc = datetime(2026, 12, 24, 10, 45, 0, tzinfo=timezone.utc)
        reset_utc, reset_ist = format_reset_ist(3600, now_utc=now_utc)
        self.assertEqual(reset_utc, "2026-12-24T11:45:00+00:00")
        self.assertEqual(reset_ist, "24 Dec 2026, 5:15 PM IST")

        # 1. Primary hits daily quota -> NO sleep, NO retry primary, tries backup once -> succeeds
        calls = []

        def primary_daily_backup_ok(**kwargs):
            calls.append(kwargs["model"])
            if kwargs["model"] == "gemini-3-flash-preview":
                raise LLMRateLimitError(
                    "free_tier_requests PerDay exceeded",
                    retry_after_s=3600.0,
                    is_daily_quota=True,
                    reset_at_utc="2026-12-24T11:45:00+00:00",
                    reset_ist="24 Dec 2026, 5:15 PM IST",
                    model="gemini-3-flash-preview",
                )
            return "backup worked", 5, 10

        with mock.patch("core.llm.gateway.execute_provider_call", side_effect=primary_daily_backup_ok), \
             mock.patch("core.llm.gateway.time.sleep") as mock_sleep:
            resp = complete(
                agent="video_gen",
                messages=[{"role": "user", "content": "go"}],
                provider="gemini",
                model="gemini-3-flash-preview",
                backup={"provider": "gemini", "model": "gemini-3.5-flash"},
                db_path=self.db_path,
            )
        self.assertTrue(resp.backup_used)
        self.assertEqual(calls, ["gemini-3-flash-preview", "gemini-3.5-flash"])
        mock_sleep.assert_not_called()

        # 2. Primary hits long retryDelay (>60s) AND backup hits 429 -> NO sleep, raises LLMQuotaExhaustedError
        calls.clear()

        def both_429(**kwargs):
            calls.append(kwargs["model"])
            if kwargs["model"] == "gemini-3-flash-preview":
                raise LLMRateLimitError(
                    "PerDay quota hit",
                    retry_after_s=7200.0,
                    is_daily_quota=True,
                    reset_at_utc="2026-12-24T13:00:00+00:00",
                    reset_ist="24 Dec 2026, 6:30 PM IST",
                    model="gemini-3-flash-preview",
                )
            raise LLMRateLimitError(
                "backup rate limited",
                retry_after_s=1800.0,
                is_daily_quota=True,
                reset_at_utc="2026-12-24T12:00:00+00:00",
                reset_ist="24 Dec 2026, 5:30 PM IST",
                model="gemini-3.5-flash",
            )

        with mock.patch("core.llm.gateway.execute_provider_call", side_effect=both_429), \
             mock.patch("core.llm.gateway.time.sleep") as mock_sleep:
            with self.assertRaises(LLMQuotaExhaustedError) as qctx:
                complete(
                    agent="video_gen",
                    messages=[{"role": "user", "content": "go"}],
                    provider="gemini",
                    model="gemini-3-flash-preview",
                    backup={"provider": "gemini", "model": "gemini-3.5-flash"},
                    db_path=self.db_path,
                )
        self.assertEqual(calls, ["gemini-3-flash-preview", "gemini-3.5-flash"])
        mock_sleep.assert_not_called()
        # Earliest reset time chosen
        self.assertEqual(qctx.exception.reset_at_utc, "2026-12-24T12:00:00+00:00")
        self.assertEqual(qctx.exception.reset_ist, "24 Dec 2026, 5:30 PM IST")

        # 3. Retry delay > 60s with NO backup -> NO sleep, raises LLMQuotaExhaustedError
        calls.clear()

        def long_delay_only(**kwargs):
            calls.append(kwargs["model"])
            raise LLMRateLimitError("quota retry in 999s", retry_after_s=999.0)

        with mock.patch("core.llm.gateway.execute_provider_call", side_effect=long_delay_only), \
             mock.patch("core.llm.gateway.time.sleep") as mock_sleep:
            with self.assertRaises(LLMQuotaExhaustedError) as qctx2:
                complete(
                    agent="video_gen",
                    messages=[{"role": "user", "content": "go"}],
                    provider="gemini",
                    model="gemini-3-flash-preview",
                    backup={"model": ""},
                    db_path=self.db_path,
                )
        self.assertEqual(calls, ["gemini-3-flash-preview"])
        mock_sleep.assert_not_called()
        self.assertIsNotNone(qctx2.exception.reset_at_utc)
        self.assertIsNotNone(qctx2.exception.reset_ist)

        # Verify OpenAI-compat 429 detects insufficient_quota as daily quota
        from core.llm.providers import _call_openai_compat_rest
        oai_429 = mock.Mock(status_code=429, headers={})
        oai_429.text = json.dumps({"error": {"code": "insufficient_quota", "message": "Quota exceeded"}})
        oai_429.json.return_value = {"error": {"code": "insufficient_quota", "message": "Quota exceeded"}}
        with mock.patch("core.llm.providers.requests.post", return_value=oai_429):
            with self.assertRaises(LLMRateLimitError) as octx:
                _call_openai_compat_rest(
                    model="gpt-4o",
                    messages=[{"role": "user", "content": "hi"}],
                    api_key="sk-test-key",
                )
        self.assertTrue(octx.exception.is_daily_quota)
        self.assertIsNotNone(octx.exception.reset_at_utc)
        self.assertIsNotNone(octx.exception.reset_ist)

    def test_gemini_thinking_level_sent_only_for_gemini_3_and_4_plus(self):
        """Prompt 4 Item 2: thinkingConfig.thinkingLevel sent for Gemini 3/4+, omitted for Gemini 2.5."""
        from unittest import mock
        from core.llm.providers import _call_gemini_rest, supports_gemini_thinking_level

        self.assertTrue(supports_gemini_thinking_level("gemini-3-flash-preview"))
        self.assertTrue(supports_gemini_thinking_level("gemini-4-hydrogen"))
        self.assertTrue(supports_gemini_thinking_level("models/gemini-3.5-flash"))
        self.assertTrue(supports_gemini_thinking_level("gemini-helium"))
        self.assertFalse(supports_gemini_thinking_level("gemini-2.5-flash"))
        self.assertFalse(supports_gemini_thinking_level("gemini-2.5-flash-lite"))
        self.assertFalse(supports_gemini_thinking_level("gemini-omni-1.2-flash"))

        ok_resp = mock.Mock(status_code=200)
        ok_resp.json.return_value = {
            "candidates": [{"content": {"parts": [{"text": "ok"}]}, "finishReason": "STOP"}],
            "usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": 3},
        }

        for model_name in ("gemini-3-flash-preview", "gemini-4-hydrogen"):
            with mock.patch("core.llm.providers.requests.post", return_value=ok_resp) as mock_post:
                _call_gemini_rest(
                    model=model_name,
                    messages=[{"role": "user", "content": "hi"}],
                    api_key="test-key",
                    thinking_level="low",
                )
                gen_cfg = mock_post.call_args[1]["json"]["generationConfig"]
                self.assertEqual(gen_cfg.get("thinkingConfig"), {"thinkingLevel": "low"})
                self.assertNotIn("thinkingBudget", gen_cfg.get("thinkingConfig", {}))

        with mock.patch("core.llm.providers.requests.post", return_value=ok_resp) as mock_post:
            _call_gemini_rest(
                model="gemini-2.5-flash",
                messages=[{"role": "user", "content": "hi"}],
                api_key="test-key",
                thinking_level="low",
            )
            gen_cfg_25 = mock_post.call_args[1]["json"]["generationConfig"]
            self.assertNotIn("thinkingConfig", gen_cfg_25)

    def test_max_tokens_truncation_logs_tokens_and_retries_concise_without_partial_json(self):
        """Prompt 4 Item 2: MAX_TOKENS records tokens, skips broken JSON repair, retries ONCE from original prompt."""
        from unittest import mock
        from core.llm.providers import LLMTruncatedError, _call_gemini_rest

        # 1. Direct _call_gemini_rest raises LLMTruncatedError with thoughtsTokenCount included
        trunc_resp = mock.Mock(status_code=200)
        trunc_resp.json.return_value = {
            "candidates": [
                {
                    "content": {"parts": [{"text": '{"html": "<div>BROKEN_PARTIAL_JSON'}]},
                    "finishReason": "MAX_TOKENS",
                }
            ],
            "usageMetadata": {
                "promptTokenCount": 100,
                "candidatesTokenCount": 400,
                "thoughtsTokenCount": 200,
            },
        }
        with mock.patch("core.llm.providers.requests.post", return_value=trunc_resp):
            with self.assertRaises(LLMTruncatedError) as tctx:
                _call_gemini_rest(
                    model="gemini-3-flash-preview",
                    messages=[{"role": "user", "content": "make html"}],
                    api_key="test-key",
                )
        self.assertEqual(tctx.exception.tokens_in, 100)
        self.assertEqual(tctx.exception.tokens_out, 600)

        # 2. Gateway records truncated attempt tokens, does NOT send partial JSON, retries once concisely
        recorded_calls = []

        def fake_exec(**kwargs):
            recorded_calls.append(kwargs)
            if len(recorded_calls) == 1:
                raise LLMTruncatedError(
                    "MAX_TOKENS",
                    tokens_in=111,
                    tokens_out=555,
                    model="gemini-3-flash-preview",
                    partial_text='{"html": "BROKEN_PARTIAL_SHOULD_NOT_APPEAR"}',
                )
            return json.dumps({"html": "<div>ok</div>"}), 120, 80

        with mock.patch("core.llm.gateway.execute_provider_call", side_effect=fake_exec):
            resp = complete(
                agent="video_gen",
                messages=[{"role": "user", "content": "Build scene 1"}],
                json_schema={"type": "object", "required": ["html"]},
                provider="gemini",
                model="gemini-3-flash-preview",
                thinking_level="low",
                backup={"provider": "gemini", "model": "gemini-3.5-flash"},
                db_path=self.db_path,
            )

        self.assertEqual(len(recorded_calls), 2)
        self.assertEqual(recorded_calls[0]["thinking_level"], "low")
        retry_msgs_str = json.dumps(recorded_calls[1]["messages"])
        self.assertIn("Build scene 1", retry_msgs_str)
        self.assertIn("concise", retry_msgs_str.lower())
        self.assertNotIn("BROKEN_PARTIAL_SHOULD_NOT_APPEAR", retry_msgs_str)
        self.assertEqual(resp.data, {"html": "<div>ok</div>"})

        conn = sqlite3.connect(self.db_path)
        try:
            rows = conn.execute(
                "SELECT tokens_in, tokens_out, success, error FROM llm_calls ORDER BY id"
            ).fetchall()
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0][0], 111)
            self.assertEqual(rows[0][1], 555)
            self.assertEqual(rows[0][2], 0)
            self.assertEqual(rows[1][0], 120)
            self.assertEqual(rows[1][1], 80)
            self.assertEqual(rows[1][2], 1)
        finally:
            conn.close()

        # 3. If retry is ALSO truncated, both attempts logged and LLMError raised without repair
        db2 = Path(self.tmp_dir.name) / "test_trunc_fail.db"
        trunc_calls = 0

        def always_trunc(**kwargs):
            nonlocal trunc_calls
            trunc_calls += 1
            raise LLMTruncatedError(
                "MAX_TOKENS",
                tokens_in=50 * trunc_calls,
                tokens_out=300 * trunc_calls,
                model="gemini-3-flash-preview",
                partial_text="BROKEN",
            )

        with mock.patch("core.llm.gateway.execute_provider_call", side_effect=always_trunc):
            with self.assertRaises(LLMError) as err_ctx:
                complete(
                    agent="video_gen",
                    messages=[{"role": "user", "content": "Build scene 2"}],
                    json_schema={"type": "object", "required": ["html"]},
                    provider="gemini",
                    model="gemini-3-flash-preview",
                    backup={"provider": "gemini", "model": "gemini-3.5-flash"},
                    db_path=db2,
                )
        self.assertEqual(trunc_calls, 2)
        self.assertIn("truncated", str(err_ctx.exception).lower())
        conn2 = sqlite3.connect(db2)
        try:
            rows2 = conn2.execute(
                "SELECT tokens_in, tokens_out, success FROM llm_calls ORDER BY id"
            ).fetchall()
            self.assertEqual(rows2, [(50, 300, 0), (100, 600, 0)])
        finally:
            conn2.close()

    def test_provider_quirks_openai_reasoning_and_anthropic_claude(self):
        """Prompt 4 Item 3: o3-mini/gpt-5 token/temp quirks, Anthropic native API, openai_compat backward compat."""
        from unittest import mock
        from core.llm.providers import LLMTruncatedError, execute_provider_call

        oai_ok = mock.Mock(status_code=200)
        oai_ok.json.return_value = {
            "choices": [{"message": {"content": '{"ok": true}'}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 20},
        }

        # o3-mini: max_completion_tokens + NO temperature
        with mock.patch("core.llm.providers.requests.post", return_value=oai_ok) as mock_post:
            execute_provider_call(
                provider="openai",
                model="o3-mini",
                agent="content",
                messages=[{"role": "user", "content": "hi"}],
                temperature=0.7,
                max_tokens=1024,
                expect_json=True,
                api_key="sk-test",
            )
            payload = mock_post.call_args[1]["json"]
            self.assertEqual(payload.get("max_completion_tokens"), 1024)
            self.assertNotIn("max_tokens", payload)
            self.assertNotIn("temperature", payload)
            self.assertEqual(payload.get("response_format"), {"type": "json_object"})

        # gpt-5: max_completion_tokens
        with mock.patch("core.llm.providers.requests.post", return_value=oai_ok) as mock_post:
            execute_provider_call(
                provider="openai_compat",
                model="gpt-5",
                agent="content",
                messages=[{"role": "user", "content": "hi"}],
                temperature=0.5,
                max_tokens=2048,
                api_key="sk-test",
            )
            payload = mock_post.call_args[1]["json"]
            self.assertEqual(payload.get("max_completion_tokens"), 2048)
            self.assertNotIn("max_tokens", payload)
            self.assertEqual(payload.get("temperature"), 0.5)

        # Standard openai_compat model: max_tokens + temperature + Bearer auth
        with mock.patch("core.llm.providers.requests.post", return_value=oai_ok) as mock_post:
            execute_provider_call(
                provider="openai_compat",
                model="gpt-4o-mini",
                agent="content",
                messages=[{"role": "user", "content": "hi"}],
                temperature=0.4,
                max_tokens=512,
                base_url="https://api.openai.com/v1",
                api_key="sk-std",
            )
            payload = mock_post.call_args[1]["json"]
            headers = mock_post.call_args[1]["headers"]
            self.assertEqual(payload.get("max_tokens"), 512)
            self.assertNotIn("max_completion_tokens", payload)
            self.assertEqual(payload.get("temperature"), 0.4)
            self.assertEqual(headers.get("Authorization"), "Bearer sk-std")

        # Anthropic native via provider='anthropic' AND legacy openai_compat pointing at api.anthropic.com
        anth_ok = mock.Mock(status_code=200)
        anth_ok.json.return_value = {
            "content": [{"type": "text", "text": "hello from claude"}],
            "usage": {"input_tokens": 33, "output_tokens": 44},
            "stop_reason": "end_turn",
        }
        for prov, base_url in (
            ("anthropic", None),
            ("openai_compat", "https://api.anthropic.com/v1/"),
        ):
            with mock.patch("core.llm.providers.requests.post", return_value=anth_ok) as mock_post:
                text, t_in, t_out = execute_provider_call(
                    provider=prov,
                    model="claude-sonnet-4",
                    agent="video_gen",
                    messages=[
                        {"role": "system", "content": "SYS RULE"},
                        {"role": "user", "content": "make video"},
                    ],
                    expect_json=True,
                    base_url=base_url,
                    api_key="sk-ant-test",
                )
            self.assertEqual((text, t_in, t_out), ("hello from claude", 33, 44))
            url = mock_post.call_args[0][0]
            headers = mock_post.call_args[1]["headers"]
            payload = mock_post.call_args[1]["json"]
            self.assertTrue(url.endswith("/v1/messages"))
            self.assertEqual(headers.get("x-api-key"), "sk-ant-test")
            self.assertEqual(headers.get("anthropic-version"), "2023-06-01")
            self.assertNotIn("Authorization", headers)
            self.assertEqual(payload.get("system"), "SYS RULE")
            self.assertNotIn("response_format", payload)
            self.assertEqual(payload.get("messages"), [{"role": "user", "content": "make video"}])
            self.assertGreater(payload.get("max_tokens", 0), 0)

        # Anthropic stop_reason == "max_tokens" raises LLMTruncatedError
        anth_trunc = mock.Mock(status_code=200)
        anth_trunc.json.return_value = {
            "content": [{"type": "text", "text": "partial"}],
            "usage": {"input_tokens": 11, "output_tokens": 22},
            "stop_reason": "max_tokens",
        }
        with mock.patch("core.llm.providers.requests.post", return_value=anth_trunc):
            with self.assertRaises(LLMTruncatedError) as actx:
                execute_provider_call(
                    provider="claude",
                    model="claude-sonnet-4",
                    agent="video_gen",
                    messages=[{"role": "user", "content": "go"}],
                    api_key="sk-ant-test",
                )
        self.assertEqual((actx.exception.tokens_in, actx.exception.tokens_out), (11, 22))


if __name__ == "__main__":
    unittest.main()
