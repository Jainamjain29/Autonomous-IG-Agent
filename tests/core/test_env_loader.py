"""Regression tests for core/env.py central .env loader (including subprocess test)."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


class TestEnvLoader(unittest.TestCase):
    def test_subprocess_loads_temp_dotenv_from_different_cwd(self):
        """Fresh Python process running from a temp CWD reads GEMINI_API_KEY and CORE_DB_PATH from .env."""
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            env_file = tmp / ".env"
            expected_db = str(tmp / "custom_core.db")
            expected_key = "test-only-dummy-key-9999"
            env_file.write_text(
                f"GEMINI_API_KEY={expected_key}\nCORE_DB_PATH={expected_db}\n",
                encoding="utf-8",
            )
            cwd_dir = tmp / "other_cwd"
            cwd_dir.mkdir()

            script = (
                f"import sys, os; from pathlib import Path; "
                f"sys.path.insert(0, {str(REPO_ROOT)!r}); "
                f"import core.env as ce; "
                f"ce.PROJECT_ROOT = Path({str(tmp)!r}); "
                f"ce.reset_env_loader(); "
                f"from core.llm.db import get_core_db_path; "
                f"from core.settings.service import resolve_api_key; "
                f"db = str(get_core_db_path()); "
                f"key = resolve_api_key('GEMINI_API_KEY', db_path=Path({expected_db!r})); "
                f"assert db == {expected_db!r}, f'got db={{db}}'; "
                f"assert key == {expected_key!r}, f'got key={{key}}'; "
                f"print('ENV_OK')"
            )
            child_env = {
                k: v
                for k, v in os.environ.items()
                if k not in ("GEMINI_API_KEY", "CORE_DB_PATH", "IG_AGENT_DISABLE_DOTENV")
            }
            proc = subprocess.run(
                [sys.executable, "-c", script],
                cwd=str(cwd_dir),
                env=child_env,
                capture_output=True,
                text=True,
                timeout=20,
            )
            self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr}\nstdout={proc.stdout}")
            self.assertIn("ENV_OK", proc.stdout)

    def test_existing_env_vars_are_not_overridden(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            (tmp / ".env").write_text("GEMINI_API_KEY=from-dotenv\nCORE_DB_PATH=from-dotenv.db\n", encoding="utf-8")
            script = (
                f"import sys; from pathlib import Path; "
                f"sys.path.insert(0, {str(REPO_ROOT)!r}); "
                f"import core.env as ce; "
                f"ce.PROJECT_ROOT = Path({str(tmp)!r}); "
                f"ce.reset_env_loader(); "
                f"ce.load_project_env(); "
                f"import os; "
                f"assert os.getenv('GEMINI_API_KEY') == 'already-set'; "
                f"print('NO_OVERRIDE_OK')"
            )
            child_env = {
                k: v
                for k, v in os.environ.items()
                if k != "IG_AGENT_DISABLE_DOTENV"
            }
            child_env["GEMINI_API_KEY"] = "already-set"
            proc = subprocess.run(
                [sys.executable, "-c", script],
                env=child_env,
                capture_output=True,
                text=True,
                timeout=20,
            )
            self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr}")
            self.assertIn("NO_OVERRIDE_OK", proc.stdout)

    def test_disable_env_var_skips_dotenv(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            (tmp / ".env").write_text("TEST_SECRET_SHOULD_NOT_LOAD=yes\n", encoding="utf-8")
            script = (
                f"import sys, os; from pathlib import Path; "
                f"sys.path.insert(0, {str(REPO_ROOT)!r}); "
                f"import core.env as ce; "
                f"ce.PROJECT_ROOT = Path({str(tmp)!r}); "
                f"ce.reset_env_loader(); "
                f"loaded = ce.load_project_env(); "
                f"assert loaded is False; "
                f"assert os.getenv('TEST_SECRET_SHOULD_NOT_LOAD') is None; "
                f"print('DISABLED_OK')"
            )
            child_env = dict(os.environ)
            child_env["IG_AGENT_DISABLE_DOTENV"] = "1"
            child_env.pop("TEST_SECRET_SHOULD_NOT_LOAD", None)
            proc = subprocess.run(
                [sys.executable, "-c", script],
                env=child_env,
                capture_output=True,
                text=True,
                timeout=20,
            )
            self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr}")
            self.assertIn("DISABLED_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
