"""Unit tests for core.storage, user_id ownership, key/social isolation, and WAITING_FOR_QUOTA."""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from cryptography.fernet import Fernet

from core.agent import BaseAgent
from core.contracts import AgentResult, AgentTask, RunSpec
from core.llm.db import list_llm_calls, log_llm_call
from core.pipeline import (
    approve,
    create_run as pipeline_create_run,
    execute_run,
    get_status,
    list_runs as pipeline_list_runs,
    publish,
    reject,
    resolve_publish_uncertain,
    resume_run,
    run_pipeline,
)
from core.registry import clear_registry, register_agent
from core.runfolder import create_run, detect_interrupted, list_runs, load_run, save_run
from core.settings import service, store
from core.storage import LocalSQLiteStorage, get_storage, set_default_storage


class _FakeContentAgent(BaseAgent):
    def __init__(self, calls=None):
        super().__init__(name="content")
        self.calls = calls if calls is not None else []
        self.seen_user_ids = []

    def run(self, task: AgentTask) -> AgentResult:
        self.calls.append("content")
        self.seen_user_ids.append(task.user_id)
        plan_path = self.write_output_json(
            task,
            "plan.json",
            {"title": "T", "topic": task.spec.topic or "Topic", "script": "S", "scenes": []},
        )
        return AgentResult(status="ok", outputs={"plan": str(plan_path)}, summary="Content ok")


class _FakeQuotaVideoAgent(BaseAgent):
    def __init__(self, wait_once=True, calls=None):
        super().__init__(name="video_gen")
        self.wait_once = wait_once
        self.waited = False
        self.calls = calls if calls is not None else []
        self.seen_user_ids = []

    def run(self, task: AgentTask) -> AgentResult:
        self.calls.append("video_gen")
        self.seen_user_ids.append(task.user_id)
        if self.wait_once and not self.waited:
            self.waited = True
            return AgentResult(
                status="waiting_for_quota",
                outputs={"partial": str(Path(task.run_dir) / "video_gen" / "clip_1.mp4")},
                summary="Quota exhausted until reset",
                error="Daily quota reached",
                meta={
                    "quota_reset_at": "2026-12-25T08:00:00+00:00",
                    "quota_reset_ist": "25 Dec 2026, 01:30 PM IST",
                },
            )
        clips_path = self.write_output_json(task, "clips.json", {"clips": [{"scene_id": 1}]})
        return AgentResult(status="ok", outputs={"clips": str(clips_path)}, summary="Clips ok")


class _FakeSyncMergeAgent(BaseAgent):
    def __init__(self, calls=None):
        super().__init__(name="sync_merge")
        self.calls = calls if calls is not None else []

    def run(self, task: AgentTask) -> AgentResult:
        self.calls.append("sync_merge")
        video_file = Path(task.run_dir) / "sync_merge" / "final_video.mp4"
        video_file.parent.mkdir(parents=True, exist_ok=True)
        video_file.write_bytes(b"video-bytes")
        out_path = self.write_output_json(task, "output.json", {"video_path": "sync_merge/final_video.mp4"})
        return AgentResult(status="ok", outputs={"video": str(out_path)}, summary="Merged")


class _FakeQCAgent(BaseAgent):
    def __init__(self, calls=None):
        super().__init__(name="qc")
        self.calls = calls if calls is not None else []

    def run(self, task: AgentTask) -> AgentResult:
        self.calls.append("qc")
        report_path = self.write_output_json(task, "report.json", {"passed": True, "checks": []})
        return AgentResult(status="ok", outputs={"report": str(report_path)}, summary="QC ok")


class _FakePostingAgent(BaseAgent):
    def __init__(self, post_status="published"):
        super().__init__(name="posting")
        self.post_status = post_status
        self.seen_user_ids = []

    def run(self, task: AgentTask) -> AgentResult:
        self.seen_user_ids.append(task.user_id)
        res_path = self.write_output_json(
            task,
            "result.json",
            {"posts": [{"platform": "instagram", "status": self.post_status, "platform_post_id": "123"}]},
        )
        return AgentResult(status="ok", outputs={"result": str(res_path)}, summary=self.post_status)


class TestLocalSQLiteStorageCRUD(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "core.db"
        self.runs_dir = Path(self.tmpdir.name) / "runs"
        self.storage = LocalSQLiteStorage(db_path=self.db_path, base_dir=self.runs_dir)

    def tearDown(self):
        set_default_storage(None)
        self.tmpdir.cleanup()

    def test_settings_api_keys_social_accounts_llm_calls_and_runs_isolated_per_user(self):
        # Settings CRUD & isolation
        self.storage.save_agent_settings("content", "user-a", {"model": "m-a"})
        self.storage.save_agent_settings("content", "user-b", {"model": "m-b"})
        self.assertEqual(self.storage.get_agent_settings("content", "user-a"), {"model": "m-a"})
        self.assertEqual(self.storage.get_agent_settings("content", "user-b"), {"model": "m-b"})
        self.assertIsNone(self.storage.get_agent_settings("content", "local"))
        self.assertEqual(self.storage.list_agent_settings("user-a"), {"content": {"model": "m-a"}})
        self.assertTrue(self.storage.delete_agent_settings("content", "user-a"))
        self.assertIsNone(self.storage.get_agent_settings("content", "user-a"))
        self.assertEqual(self.storage.get_agent_settings("content", "user-b"), {"model": "m-b"})

        # API keys CRUD & isolation
        self.storage.save_api_key("OPENAI_API_KEY", "user-a", "ct-a", "1111")
        self.storage.save_api_key("OPENAI_API_KEY", "user-b", "ct-b", "2222")
        self.assertEqual(self.storage.get_api_key_record("OPENAI_API_KEY", "user-a")["last4"], "1111")
        self.assertEqual(self.storage.get_api_key_record("OPENAI_API_KEY", "user-b")["last4"], "2222")
        self.assertIsNone(self.storage.get_api_key_record("OPENAI_API_KEY", "local"))
        self.assertNotIn("ciphertext", self.storage.list_api_keys("user-a")[0])
        self.assertTrue(self.storage.delete_api_key("OPENAI_API_KEY", "user-a"))
        self.assertIsNone(self.storage.get_api_key_record("OPENAI_API_KEY", "user-a"))
        self.assertIsNotNone(self.storage.get_api_key_record("OPENAI_API_KEY", "user-b"))

        # Social accounts CRUD, primary key (user_id, platform), & isolation
        self.storage.save_social_account(
            "instagram", "user-a", "111", "enc-a", expires_at="2027-01-01", metadata={"handle": "@a"}
        )
        self.storage.save_social_account(
            "instagram", "user-b", "222", "enc-b", expires_at="2027-02-01", metadata={"handle": "@b"}
        )
        rec_a = self.storage.get_social_account_record("instagram", "user-a")
        rec_b = self.storage.get_social_account_record("instagram", "user-b")
        self.assertEqual(rec_a["account_id"], "111")
        self.assertEqual(rec_a["encrypted_token"], "enc-a")
        self.assertEqual(rec_a["metadata"], {"handle": "@a"})
        self.assertEqual(rec_b["account_id"], "222")
        self.assertIsNone(self.storage.get_social_account_record("instagram", "local"))

        listed_a = self.storage.list_social_accounts("user-a")
        self.assertEqual(len(listed_a), 1)
        self.assertNotIn("encrypted_token", listed_a[0])

        conn = sqlite3.connect(self.db_path)
        try:
            pk_cols = [
                row[1]
                for row in sorted(
                    (r for r in conn.execute("PRAGMA table_info(social_accounts)") if r[5] > 0),
                    key=lambda r: r[5],
                )
            ]
        finally:
            conn.close()
        self.assertEqual(pk_cols, ["user_id", "platform"])

        self.assertTrue(self.storage.delete_social_account("instagram", "user-a"))
        self.assertIsNone(self.storage.get_social_account_record("instagram", "user-a"))
        self.assertIsNotNone(self.storage.get_social_account_record("instagram", "user-b"))

        # LLM usage logs (nullable cost_usd) & strict user scoping
        self.storage.log_llm_call(
            "content", "gemini", "m1", 10, 20, None, 50, True, user_id="user-a"
        )
        self.storage.log_llm_call(
            "content", "openai_compat", "m2", 5, 10, 0.01, 40, True, user_id="user-b"
        )
        self.storage.log_llm_call(
            "content", "gemini", "m-local", 1, 2, 0.001, 10, True, user_id="local"
        )
        calls_a = self.storage.list_llm_calls(user_id="user-a")
        calls_b = self.storage.list_llm_calls(user_id="user-b")
        calls_local = self.storage.list_llm_calls(user_id="local")
        self.assertEqual([c["model"] for c in calls_a], ["m1"])
        self.assertIsNone(calls_a[0]["cost_usd"])
        self.assertEqual([c["model"] for c in calls_b], ["m2"])
        self.assertEqual([c["model"] for c in calls_local], ["m-local"])

        # Module wrappers route through default storage cleanly
        set_default_storage(self.storage)
        self.assertIs(get_storage(), self.storage)
        log_llm_call("qc", "fake", "mf", 1, 1, None, 5, True, user_id="user-a")
        self.assertEqual(len(list_llm_calls(user_id="user-a")), 2)
        self.assertEqual(len(service.last_calls("qc", user_id="user-b")), 0)
        self.assertEqual(len(service.last_calls("qc", user_id="user-a")), 1)

        # Runs CRUD & filtering
        run_a = self.storage.create_run(RunSpec(topic="Run A", user_id="user-a"))
        run_b = self.storage.create_run(RunSpec(topic="Run B", user_id="user-b"))
        run_dir_a = self.runs_dir / run_a
        self.storage.record_worker_start(run_dir_a, pid=12345)
        self.storage.record_worker_heartbeat(run_dir_a)
        self.storage.update_stage_status(run_dir_a, "content", "ok", summary="done")
        self.storage.clear_worker(run_dir_a)
        self.assertEqual(self.storage.load_run(run_a)["user_id"], "user-a")
        self.assertEqual([r["run_id"] for r in self.storage.list_runs(user_id="user-a")], [run_a])
        self.assertEqual([r["run_id"] for r in self.storage.list_runs(user_id="user-b")], [run_b])


class TestOwnershipKeysSocialAndQuota(unittest.TestCase):
    def setUp(self):
        clear_registry()
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "core.db"
        self.runs_dir = Path(self.tmpdir.name) / "runs"
        self.master_key = Fernet.generate_key().decode("utf-8")

        self.calls = []
        self.content = _FakeContentAgent(self.calls)
        self.video = _FakeQuotaVideoAgent(wait_once=True, calls=self.calls)
        self.sync = _FakeSyncMergeAgent(self.calls)
        self.qc = _FakeQCAgent(self.calls)
        self.posting = _FakePostingAgent()

        register_agent("content", self.content)
        register_agent("video_gen", self.video)
        register_agent("sync_merge", self.sync)
        register_agent("qc", self.qc)
        register_agent("posting", self.posting)

    def tearDown(self):
        set_default_storage(None)
        clear_registry()
        self.tmpdir.cleanup()

    def test_legacy_run_json_without_user_id_defaults_to_local(self):
        run_id = "run_legacy_0001"
        run_dir = self.runs_dir / run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "run.json").write_text(
            json.dumps(
                {
                    "run_id": run_id,
                    "status": "CREATED",
                    "created_at": "2026-01-01T00:00:00+00:00",
                    "spec": {"mode": "generate", "topic": "Legacy"},
                    "stages": {},
                }
            ),
            encoding="utf-8",
        )
        loaded = load_run(run_id, base_dir=self.runs_dir)
        self.assertEqual(loaded["user_id"], "local")
        self.assertEqual([r["run_id"] for r in list_runs(base_dir=self.runs_dir, user_id="local")], [run_id])
        self.assertEqual(list_runs(base_dir=self.runs_dir, user_id="user-b"), [])
        self.assertEqual(get_status(run_id, base_dir=self.runs_dir, user_id="local")["user_id"], "local")
        with self.assertRaises(PermissionError):
            get_status(run_id, base_dir=self.runs_dir, user_id="user-b")

    def test_cross_user_ownership_enforcement_across_pipeline(self):
        self.video.wait_once = False
        run_a = pipeline_create_run(RunSpec(topic="Owned by A"), base_dir=self.runs_dir, user_id="user-a")
        run_b = pipeline_create_run(RunSpec(topic="Owned by B"), base_dir=self.runs_dir, user_id="user-b")

        # list_runs isolation
        self.assertEqual([r["run_id"] for r in pipeline_list_runs(base_dir=self.runs_dir, user_id="user-a")], [run_a])
        self.assertEqual([r["run_id"] for r in pipeline_list_runs(base_dir=self.runs_dir, user_id="user-b")], [run_b])

        # user-b cannot touch user-a's run at any stage
        with self.assertRaises(PermissionError):
            get_status(run_a, base_dir=self.runs_dir, user_id="user-b")
        with self.assertRaises(PermissionError):
            execute_run(run_a, base_dir=self.runs_dir, user_id="user-b")
        with self.assertRaises(PermissionError):
            resume_run(run_a, base_dir=self.runs_dir, user_id="user-b")

        # user-a executes, then user-b still blocked from approve/reject/publish/resolve
        execute_run(run_a, base_dir=self.runs_dir, user_id="user-a")
        self.assertEqual(self.content.seen_user_ids[-1], "user-a")
        with self.assertRaises(PermissionError):
            approve(run_a, base_dir=self.runs_dir, user_id="user-b")
        with self.assertRaises(PermissionError):
            reject(run_a, reason="nope", base_dir=self.runs_dir, user_id="user-b")

        approve(run_a, base_dir=self.runs_dir, user_id="user-a")
        with self.assertRaises(PermissionError):
            publish(run_a, base_dir=self.runs_dir, user_id="user-b")

        # Put run_a into PUBLISH_UNCERTAIN and verify user-b cannot resolve it
        meta = load_run(run_a, base_dir=self.runs_dir)
        meta["status"] = "PUBLISH_UNCERTAIN"
        save_run(self.runs_dir / run_a, meta)
        with self.assertRaises(PermissionError):
            resolve_publish_uncertain(run_a, is_published=False, confirmed_not_live=True, base_dir=self.runs_dir, user_id="user-b")

        # user-a resolves and publishes cleanly
        resolve_publish_uncertain(run_a, is_published=False, confirmed_not_live=True, base_dir=self.runs_dir, user_id="user-a")
        res = publish(run_a, base_dir=self.runs_dir, user_id="user-a")
        self.assertEqual(res.status, "ok")
        self.assertEqual(self.posting.seen_user_ids[-1], "user-a")

    def test_api_key_isolation_blocks_env_fallback_for_non_local(self):
        with mock.patch.dict(
            os.environ,
            {
                "SETTINGS_MASTER_KEY": self.master_key,
                "OPENAI_API_KEY": "sk-server-env-openai-1234",
                "GEMINI_API_KEY": "AIzaServerEnvGemini5678",
            },
            clear=False,
        ):
            service.set_api_key("OPENAI_API_KEY", "sk-user-a-openai-aaaa", user_id="user-a", db_path=self.db_path)

            # local falls back to env
            self.assertEqual(service.resolve_api_key("OPENAI_API_KEY", "local", db_path=self.db_path), "sk-server-env-openai-1234")
            self.assertEqual(service.get_api_key_status("OPENAI_API_KEY", "local", db_path=self.db_path)["status"], "env")
            self.assertEqual(service.resolve_api_key("GEMINI_API_KEY", "local", db_path=self.db_path), "AIzaServerEnvGemini5678")

            # user-a gets its own saved key, NOT env GEMINI_API_KEY
            self.assertEqual(service.resolve_api_key("OPENAI_API_KEY", "user-a", db_path=self.db_path), "sk-user-a-openai-aaaa")
            self.assertIsNone(service.resolve_api_key("GEMINI_API_KEY", "user-a", db_path=self.db_path))
            self.assertEqual(service.get_api_key_status("GEMINI_API_KEY", "user-a", db_path=self.db_path)["status"], "missing")

            # user-b gets None and missing for BOTH (never env, never user-a)
            self.assertIsNone(service.resolve_api_key("OPENAI_API_KEY", "user-b", db_path=self.db_path))
            self.assertIsNone(service.resolve_api_key("GEMINI_API_KEY", "user-b", db_path=self.db_path))
            self.assertEqual(service.get_api_key_status("OPENAI_API_KEY", "user-b", db_path=self.db_path)["status"], "missing")
            self.assertEqual(service.get_api_key_status("GEMINI_API_KEY", "user-b", db_path=self.db_path)["status"], "missing")

    def test_thinking_level_validation(self):
        service.save_agent_config(
            "content",
            "local",
            {"provider": "gemini", "model": "gemini-2.5-flash", "thinking_level": "HIGH"},
            db_path=self.db_path,
        )
        self.assertEqual(store.get_agent_settings("content", "local", db_path=self.db_path)["thinking_level"], "high")

        # Empty string / None accepted cleanly
        service.save_agent_config(
            "content",
            "local",
            {"provider": "gemini", "model": "gemini-2.5-flash", "thinking_level": ""},
            db_path=self.db_path,
        )
        self.assertNotIn("thinking_level", store.get_agent_settings("content", "local", db_path=self.db_path))

        with self.assertRaises(ValueError):
            service.save_agent_config(
                "content",
                "local",
                {"provider": "gemini", "model": "gemini-2.5-flash", "thinking_level": "turbo"},
                db_path=self.db_path,
            )

    def test_social_account_encryption_and_env_isolation(self):
        plaintext_a = "IGAA_PLAINTEXT_SECRET_TOKEN_USER_A_7890"
        env_token = "IGAA_SERVER_ENV_SOCIAL_TOKEN_4321"
        with mock.patch.dict(
            os.environ,
            {
                "SETTINGS_MASTER_KEY": self.master_key,
                "META_ACCESS_TOKEN": env_token,
                "IG_USER_ID": "999000111",
                "META_TOKEN_EXPIRES_AT": "2027-06-01T00:00:00+00:00",
            },
            clear=False,
        ):
            status_saved = service.set_social_account(
                "instagram",
                "111222333",
                plaintext_a,
                expires_at="2027-05-01T00:00:00+00:00",
                user_id="user-a",
                db_path=self.db_path,
            )
            self.assertTrue(status_saved["configured"])
            self.assertEqual(status_saved["source"], "saved")
            self.assertEqual(status_saved["last4"], "7890")
            self.assertNotIn(plaintext_a, json.dumps(status_saved))

            # Raw DB bytes must NEVER contain plaintext IGAA token
            raw_bytes = self.db_path.read_bytes()
            self.assertNotIn(plaintext_a.encode("utf-8"), raw_bytes)

            # user-a gets decrypted saved token
            acct_a = service.get_social_account("instagram", user_id="user-a", db_path=self.db_path)
            self.assertEqual(acct_a["access_token"], plaintext_a)
            self.assertEqual(acct_a["account_id"], "111222333")
            self.assertEqual(acct_a["source"], "saved")

            # list_social_accounts never exposes plaintext token
            listed_a = service.list_social_accounts(user_id="user-a", db_path=self.db_path)
            self.assertEqual(len(listed_a), 1)
            self.assertNotIn(plaintext_a, json.dumps(listed_a))

            # user-b NEVER falls back to .env META_ACCESS_TOKEN
            self.assertIsNone(service.get_social_account("instagram", user_id="user-b", db_path=self.db_path))
            status_b = service.get_social_account_status("instagram", user_id="user-b", db_path=self.db_path)
            self.assertFalse(status_b["configured"])
            self.assertEqual(status_b["source"], "missing")

            # local still falls back to .env
            acct_local = service.get_social_account("instagram", user_id="local", db_path=self.db_path)
            self.assertEqual(acct_local["access_token"], env_token)
            self.assertEqual(acct_local["account_id"], "999000111")
            self.assertEqual(acct_local["source"], "env")

    def test_waiting_for_quota_pause_preserved_and_resumes_cleanly(self):
        run_id = run_pipeline(RunSpec(topic="Quota Test", user_id="user-a"), base_dir=self.runs_dir)
        st = get_status(run_id, base_dir=self.runs_dir, user_id="user-a")
        self.assertEqual(st["status"], "WAITING_FOR_QUOTA")
        self.assertEqual(st["stages"]["content"]["status"], "ok")
        self.assertEqual(st["stages"]["video_gen"]["status"], "waiting_for_quota")
        self.assertEqual(st["quota_reset_at"], "2026-12-25T08:00:00+00:00")
        self.assertEqual(st["quota_reset_ist"], "25 Dec 2026, 01:30 PM IST")
        self.assertIsNone(st["worker_pid"])
        self.assertEqual(self.calls, ["content", "video_gen"])

        # Even with a dead worker PID, detect_interrupted MUST preserve WAITING_FOR_QUOTA
        fake_dead = dict(st, worker_pid=999999)
        with mock.patch("core.runfolder.is_pid_alive", return_value=False):
            self.assertEqual(detect_interrupted(fake_dead)["status"], "WAITING_FOR_QUOTA")

        events = (self.runs_dir / run_id / "events.jsonl").read_text(encoding="utf-8")
        self.assertIn("run_waiting_for_quota", events)

        # Resume restarts from video_gen and skips already-finished content stage
        self.calls.clear()
        resume_run(run_id, base_dir=self.runs_dir, user_id="user-a")
        st_after = get_status(run_id, base_dir=self.runs_dir, user_id="user-a")
        self.assertEqual(st_after["status"], "PENDING_APPROVAL")
        self.assertEqual(self.calls, ["video_gen", "sync_merge", "qc"])
        self.assertNotIn("quota_reset_at", st_after)
        self.assertNotIn("quota_reset_ist", st_after)

    def test_contracts_user_id_and_result_meta_roundtrip(self):
        spec = RunSpec.from_dict({"mode": "generate", "topic": "Legacy"})
        self.assertEqual(spec.user_id, "local")
        self.assertEqual(RunSpec.from_dict({"user_id": ""}).user_id, "local")
        task = AgentTask(run_id="r1", run_dir="/tmp/r1", spec=RunSpec(user_id="user-x"), user_id="user-x")
        self.assertEqual(task.to_dict()["user_id"], "user-x")
        res = AgentResult(status="waiting_for_quota", meta={"quota_reset_at": "t1"})
        self.assertEqual(AgentResult.from_dict(res.to_dict()).meta, {"quota_reset_at": "t1"})


if __name__ == "__main__":
    unittest.main()
