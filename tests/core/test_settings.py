"""Tests for core.settings crypto, store, service, gateway integration, and dashboard."""
from __future__ import annotations

import ast
import io
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from cryptography.fernet import Fernet

from core.llm.db import get_core_db_path, init_core_db, log_llm_call
from core.llm.gateway import complete
from core.llm.providers import LLMError
from core.settings import crypto, store, service
from core.settings.init_key import init_key
from core.testing import FakeLLM


class TestSettingsCrypto(unittest.TestCase):
    def setUp(self):
        self.test_key = Fernet.generate_key()
        self.plaintext = "sk-test-secret-api-key-1234567890"

    def test_encrypt_decrypt_roundtrip(self):
        ciphertext = crypto.encrypt(self.plaintext, master_key=self.test_key)
        self.assertNotEqual(ciphertext, self.plaintext)
        decrypted = crypto.decrypt(ciphertext, master_key=self.test_key)
        self.assertEqual(decrypted, self.plaintext)

    def test_wrong_master_key_raises_error(self):
        other_key = Fernet.generate_key()
        ciphertext = crypto.encrypt(self.plaintext, master_key=self.test_key)
        with self.assertRaises(ValueError) as ctx:
            crypto.decrypt(ciphertext, master_key=other_key)
        self.assertIn("invalid SETTINGS_MASTER_KEY", str(ctx.exception))

    def test_corrupted_ciphertext_raises_error(self):
        with self.assertRaises(ValueError):
            crypto.decrypt("invalid-corrupted-token", master_key=self.test_key)

    def test_missing_master_key_raises_error(self):
        with patch.dict(os.environ, {}, clear=True):
            with patch("core.settings.crypto.find_dotenv_path", return_value=Path("nonexistent/.env")):
                with self.assertRaises(ValueError) as ctx:
                    crypto.get_master_key()
                self.assertIn("SETTINGS_MASTER_KEY is missing", str(ctx.exception))

    def test_init_key_appends_when_missing(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            env_file = Path(tmpdir) / ".env"
            env_file.write_text("SOME_VAR=123\n", encoding="utf-8")

            buf = io.StringIO()
            with redirect_stdout(buf):
                init_key(env_file)
            out = buf.getvalue().strip()
            self.assertEqual(out, "SETTINGS_MASTER_KEY added")

            # Check that existing content is preserved and new key appended
            content = env_file.read_text(encoding="utf-8")
            self.assertIn("SOME_VAR=123", content)
            self.assertIn("SETTINGS_MASTER_KEY=", content)

            # Running again should print 'already set' and not duplicate
            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                init_key(env_file)
            out2 = buf2.getvalue().strip()
            self.assertEqual(out2, "already set")
            self.assertEqual(content, env_file.read_text(encoding="utf-8"))


class TestSettingsStore(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "test_core.db"
        self.master_key = Fernet.generate_key()

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_db_file_bytes_never_contain_plaintext_key(self):
        plaintext_secret = "SUPER_SECRET_TOKEN_XYZ_9999"
        ciphertext = crypto.encrypt(plaintext_secret, master_key=self.master_key)
        store.save_api_key("MY_KEY", "local", ciphertext, "9999", db_path=self.db_path)

        # Inspect raw database bytes directly
        with open(self.db_path, "rb") as f:
            raw_bytes = f.read()

        self.assertNotIn(plaintext_secret.encode("utf-8"), raw_bytes)
        self.assertIn(b"9999", raw_bytes)

    def test_agent_settings_crud(self):
        cfg = {"provider": "gemini", "model": "gemini-2.5-flash", "temperature": 0.5}
        store.save_agent_settings("content", "local", cfg, db_path=self.db_path)

        loaded = store.get_agent_settings("content", "local", db_path=self.db_path)
        self.assertEqual(loaded, cfg)

        all_settings = store.list_agent_settings("local", db_path=self.db_path)
        self.assertIn("content", all_settings)

        deleted = store.delete_agent_settings("content", "local", db_path=self.db_path)
        self.assertTrue(deleted)
        self.assertIsNone(store.get_agent_settings("content", "local", db_path=self.db_path))

    def test_api_keys_crud(self):
        store.save_api_key("TEST_KEY", "local", "cipher_text_123", "1234", db_path=self.db_path)
        rec = store.get_api_key_record("TEST_KEY", "local", db_path=self.db_path)
        self.assertIsNotNone(rec)
        self.assertEqual(rec["ciphertext"], "cipher_text_123")
        self.assertEqual(rec["last4"], "1234")

        keys = store.list_api_keys("local", db_path=self.db_path)
        self.assertEqual(len(keys), 1)
        self.assertEqual(keys[0]["key_name"], "TEST_KEY")
        self.assertNotIn("ciphertext", keys[0])

        self.assertTrue(store.delete_api_key("TEST_KEY", "local", db_path=self.db_path))
        self.assertIsNone(store.get_api_key_record("TEST_KEY", "local", db_path=self.db_path))

    def test_user_id_column_migration_preserves_old_data(self):
        # Create old schema table without user_id column
        conn = sqlite3.connect(self.db_path)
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
                    ts, run_id, agent, provider, model, tokens_in, tokens_out, cost_usd, latency_ms, success, backup_used, error
                ) VALUES ('2026-11-21T00:00:00Z', 'run-1', 'content', 'gemini', 'gemini-2.5-flash', 10, 20, 0.001, 150, 1, 0, NULL)
            """)
        conn.close()

        # Run init_core_db, which should safely add user_id column
        init_core_db(self.db_path)

        conn = sqlite3.connect(self.db_path)
        cursor = conn.execute("SELECT id, agent, user_id FROM llm_calls WHERE run_id = 'run-1'")
        row = cursor.fetchone()
        conn.close()

        self.assertIsNotNone(row)
        self.assertEqual(row[1], "content")
        self.assertEqual(row[2], "local")

    def test_core_db_path_environment_variable(self):
        custom_path = Path(self.tmpdir.name) / "custom_env_core.db"
        with patch.dict(os.environ, {"CORE_DB_PATH": str(custom_path)}):
            resolved = get_core_db_path()
            self.assertEqual(resolved, custom_path)

            log_llm_call(
                agent="content",
                provider="gemini",
                model="gemini-2.5-flash",
                tokens_in=5,
                tokens_out=5,
                cost_usd=0.0001,
                latency_ms=50,
                success=True,
            )
            self.assertTrue(custom_path.exists())


class TestSettingsService(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "service_core.db"
        self.master_key = Fernet.generate_key()

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_resolution_order_saved_config_over_yaml(self):
        with patch.dict(os.environ, {"SETTINGS_MASTER_KEY": self.master_key.decode("utf-8")}):
            # Baseline yaml defaults
            base = service.get_effective_config("content", "local", db_path=self.db_path)
            self.assertEqual(base["sources"]["model"], "default")

            # Save override
            service.save_agent_config(
                "content",
                "local",
                {"provider": "gemini", "model": "custom-override-model", "temperature": 0.3},
                db_path=self.db_path,
            )

            eff = service.get_effective_config("content", "local", db_path=self.db_path)
            self.assertEqual(eff["model"], "custom-override-model")
            self.assertEqual(eff["sources"]["model"], "saved")
            self.assertEqual(eff["temperature"], 0.3)
            self.assertEqual(eff["sources"]["temperature"], "saved")
            # Timeout was not overridden, so should remain default
            self.assertEqual(eff["sources"]["timeout_s"], "default")

    def test_resolution_order_saved_key_over_env_over_missing(self):
        key_name = "TEST_API_KEY_RESOLUTION"
        with patch.dict(os.environ, {"SETTINGS_MASTER_KEY": self.master_key.decode("utf-8")}):
            # 1. Missing
            with patch.dict(os.environ, {key_name: ""}, clear=False):
                self.assertIsNone(service.resolve_api_key(key_name, "local", db_path=self.db_path))
                status = service.get_api_key_status(key_name, "local", db_path=self.db_path)
                self.assertEqual(status["status"], "missing")

            # 2. Env
            with patch.dict(os.environ, {key_name: "env-key-value-1234"}, clear=False):
                self.assertEqual(service.resolve_api_key(key_name, "local", db_path=self.db_path), "env-key-value-1234")
                status = service.get_api_key_status(key_name, "local", db_path=self.db_path)
                self.assertEqual(status["status"], "env")
                self.assertEqual(status["last4"], "1234")

                # 3. Saved in DB overrides env
                service.set_api_key(key_name, "db-saved-value-5678", "local", db_path=self.db_path)
                self.assertEqual(service.resolve_api_key(key_name, "local", db_path=self.db_path), "db-saved-value-5678")
                status = service.get_api_key_status(key_name, "local", db_path=self.db_path)
                self.assertEqual(status["status"], "saved")
                self.assertEqual(status["last4"], "5678")

    def test_validation_rejects_invalid_configs(self):
        # Unknown agent
        with self.assertRaises(ValueError) as ctx:
            service.save_agent_config("unknown_agent", "local", {"provider": "gemini", "model": "gemini-2.5-flash"})
        self.assertIn("Unknown agent", str(ctx.exception))

        # Bad provider
        with self.assertRaises(ValueError) as ctx:
            service.save_agent_config("content", "local", {"provider": "bad_provider", "model": "m"})
        self.assertIn("provider must be one of", str(ctx.exception))

        # Empty model
        with self.assertRaises(ValueError) as ctx:
            service.save_agent_config("content", "local", {"provider": "gemini", "model": ""})
        self.assertIn("model cannot be empty", str(ctx.exception))

        # openai_compat without base_url
        with self.assertRaises(ValueError) as ctx:
            service.save_agent_config("video_gen", "local", {"provider": "openai_compat", "model": "claude", "base_url": ""})
        self.assertIn("requires a non-empty 'base_url'", str(ctx.exception))

    def test_test_connection_fake_provider_with_backup_disabled(self):
        # Test connection should disable backup even if primary fails
        FakeLLM.reset()
        fake = FakeLLM.get_instance()
        fake.set_response("content", "pong")

        service.save_agent_config(
            "content",
            "local",
            {"provider": "fake", "model": "fake-model"},
            db_path=self.db_path,
        )
        res = service.test_connection("content", tier="primary", user_id="local", db_path=self.db_path)
        self.assertTrue(res["ok"])
        self.assertIsNone(res["error"])

    def test_test_connection_redacts_api_key_from_errors(self):
        secret_key = "AIzaSySecretTestKeyThatMustBeRedacted"
        with patch.dict(os.environ, {"GEMINI_API_KEY": secret_key}):
            with patch("core.llm.gateway.execute_provider_call", side_effect=RuntimeError(f"Fail with {secret_key}")):
                res = service.test_connection("content", tier="primary", user_id="local", db_path=self.db_path)
                self.assertFalse(res["ok"])
                self.assertNotIn(secret_key, res["error"])
                self.assertIn("***REDACTED***", res["error"])

    def test_last_calls_formatting(self):
        # Log primary and backup calls
        log_llm_call("content", "gemini", "gemini-2.5-flash", 10, 20, 0.001, 120, True, backup_used=False, db_path=self.db_path)
        log_llm_call("content", "gemini", "gemini-2.5-flash-lite", 10, 20, 0.0005, 90, False, backup_used=True, error="timeout", db_path=self.db_path)

        calls = service.last_calls("content", user_id="local", limit=5, db_path=self.db_path)
        self.assertEqual(len(calls), 2)
        # Check tier labels
        self.assertEqual(calls[0]["tier"], "backup")
        self.assertEqual(calls[0]["success"], False)
        self.assertEqual(calls[1]["tier"], "primary")
        self.assertEqual(calls[1]["success"], True)
        # Check IST formatted string contains AM or PM
        self.assertTrue("AM" in calls[0]["ts"] or "PM" in calls[0]["ts"])


class TestGatewayIntegration(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "gateway_test.db"
        self.master_key = Fernet.generate_key()

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_missing_api_key_raises_clear_gateway_error_naming_key(self):
        with patch.dict(os.environ, {"GEMINI_API_KEY": "", "SETTINGS_MASTER_KEY": self.master_key.decode("utf-8")}, clear=True):
            # Configure agent with specific api_key_env
            service.save_agent_config(
                "content",
                "local",
                {"provider": "gemini", "model": "gemini-2.5-flash", "api_key_env": "CUSTOM_GEMINI_KEY"},
                db_path=self.db_path,
            )
            with self.assertRaises(LLMError) as ctx:
                complete("content", [{"role": "user", "content": "hi"}], db_path=self.db_path)
            err_msg = str(ctx.exception)
            self.assertIn("CUSTOM_GEMINI_KEY", err_msg)
            self.assertIn("missing", err_msg)

    def test_complete_logs_user_id(self):
        FakeLLM.reset()
        fake = FakeLLM.get_instance()
        fake.set_response("content", "hello")

        complete("content", [{"role": "user", "content": "hi"}], provider="fake", model="fake-model", user_id="user-42", db_path=self.db_path)

        conn = sqlite3.connect(self.db_path)
        row = conn.execute("SELECT user_id, success FROM llm_calls WHERE agent = 'content'").fetchone()
        conn.close()

        self.assertIsNotNone(row)
        self.assertEqual(row[0], "user-42")
        self.assertEqual(row[1], 1)


class TestStreamlitApp(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "app_test.db"
        self.master_key = Fernet.generate_key()

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_app_renders_empty_and_saved_without_exceptions_and_no_plaintext_keys(self):
        from streamlit.testing.v1 import AppTest

        plaintext_secret = "secret-gemini-key-9876543210"
        with patch.dict(
            os.environ,
            {
                "CORE_DB_PATH": str(self.db_path),
                "SETTINGS_MASTER_KEY": self.master_key.decode("utf-8"),
            },
        ):
            # Save an encrypted key and a custom agent setting
            service.set_api_key("GEMINI_API_KEY", plaintext_secret, "local", db_path=self.db_path)
            service.save_agent_config(
                "content",
                "local",
                {"provider": "gemini", "model": "test-render-model", "temperature": 0.8},
                db_path=self.db_path,
            )

            at = AppTest.from_file("dashboard/ai_settings.py")
            at.run(timeout=10)

            self.assertEqual(len(at.exception), 0, f"AppTest raised exceptions: {at.exception}")

            # Verify that the full plaintext secret is never rendered in text, markdown, or inputs
            rendered_dump = str(at)
            self.assertNotIn(plaintext_secret, rendered_dump)


class TestSettingsIsolation(unittest.TestCase):
    def test_core_settings_never_imports_forbidden_modules(self):
        forbidden_roots = {
            "app",
            "master_loop",
            "agent_brain",
            "flow_automator",
            "assembly_line",
            "ig_service",
            "database",
            "tunnel",
            "insight",
            "agents",
        }

        settings_dir = Path(__file__).resolve().parents[2] / "core" / "settings"
        py_files = list(settings_dir.glob("*.py"))
        self.assertGreater(len(py_files), 0, "No python files found in core/settings")

        for fpath in py_files:
            source = fpath.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=str(fpath))

            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top_name = alias.name.split(".")[0]
                        self.assertNotIn(
                            top_name,
                            forbidden_roots,
                            f"{fpath.name} forbidden import '{alias.name}'",
                        )
                elif isinstance(node, ast.ImportFrom):
                    if node.module:
                        top_name = node.module.split(".")[0]
                        self.assertNotIn(
                            top_name,
                            forbidden_roots,
                            f"{fpath.name} forbidden from-import '{node.module}'",
                        )


if __name__ == "__main__":
    unittest.main()
