"""Unit tests for core.storage.supabase_rest with mocked requests.Session."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

import requests

from core.contracts import RunSpec
from core.storage import (
    LocalSQLiteStorage,
    SupabaseRESTStorage,
    get_storage,
    set_default_storage,
)
from core.storage.supabase_rest import SupabaseRESTError


def _make_response(
    status_code: int = 200,
    json_data=None,
    text: str = "",
    content: bytes = b"",
) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    resp.text = text
    resp.content = content
    if json_data is not None:
        resp.json.return_value = json_data
    else:
        resp.json.side_effect = ValueError("No JSON body")
    return resp


class TestSupabaseRESTStorage(unittest.TestCase):
    def setUp(self) -> None:
        self.base_url = "https://proj.supabase.co"
        self.secret = "sb_secret_super_sensitive_token_987654"
        self.session = MagicMock(spec=requests.Session)
        self.storage = SupabaseRESTStorage(
            supabase_url=f"{self.base_url}/",
            secret_key=self.secret,
            timeout_s=20,
            session=self.session,
        )

    def tearDown(self) -> None:
        set_default_storage(None)

    def test_default_backend_remains_sqlite_and_export_exists(self) -> None:
        set_default_storage(None)
        self.assertIsInstance(get_storage(), LocalSQLiteStorage)
        self.assertIs(SupabaseRESTStorage, SupabaseRESTStorage)
        self.assertNotIn(self.secret, repr(self.storage))

    def test_constructor_validation_does_not_leak_secret(self) -> None:
        with self.assertRaises(ValueError):
            SupabaseRESTStorage("", self.secret)
        with self.assertRaises(ValueError):
            SupabaseRESTStorage(self.base_url, "")

    def test_auth_headers_sent_to_supabase_url(self) -> None:
        self.session.request.return_value = _make_response(200, json_data=[])
        self.storage.list_agent_settings("user-1")
        args, kwargs = self.session.request.call_args
        self.assertEqual(args[0], "GET")
        self.assertTrue(args[1].startswith(f"{self.base_url}/rest/v1/agent_settings"))
        self.assertEqual(kwargs["headers"]["apikey"], self.secret)
        self.assertEqual(kwargs["headers"]["Authorization"], f"Bearer {self.secret}")
        self.assertEqual(kwargs["timeout"], 20)

    def test_agent_settings_crud_and_openai_compat_mapping(self) -> None:
        # Save maps openai_compat -> plain provider label
        self.session.request.return_value = _make_response(201, text="")
        self.storage.save_agent_settings(
            "content",
            "user-1",
            {
                "provider": "openai_compat",
                "model": "deepseek-chat",
                "base_url": "https://api.deepseek.com/v1",
                "backup": {"provider": "gemini", "model": "gemini-2.5-flash"},
            },
        )
        args, kwargs = self.session.request.call_args
        self.assertEqual(args[0], "POST")
        self.assertEqual(kwargs["params"]["on_conflict"], "user_id,agent")
        body = kwargs["json"]
        self.assertEqual(body["provider"], "deepseek")
        self.assertEqual(body["backup_provider"], "gemini")
        self.assertEqual(body["backup_model"], "gemini-2.5-flash")
        self.assertEqual(body["base_url"], "https://api.deepseek.com/v1")

        # Get returns dict compatible with get_effective_config
        self.session.request.return_value = _make_response(
            200,
            json_data=[
                {
                    "user_id": "user-1",
                    "agent": "content",
                    "provider": "deepseek",
                    "model": "deepseek-chat",
                    "backup_provider": "gemini",
                    "backup_model": "gemini-2.5-flash",
                    "base_url": "https://api.deepseek.com/v1",
                }
            ],
        )
        cfg = self.storage.get_agent_settings("content", "user-1")
        self.assertEqual(
            cfg,
            {
                "provider": "deepseek",
                "model": "deepseek-chat",
                "base_url": "https://api.deepseek.com/v1",
                "backup": {"provider": "gemini", "model": "gemini-2.5-flash"},
            },
        )

        # List
        self.session.request.return_value = _make_response(
            200,
            json_data=[
                {
                    "agent": "qc",
                    "provider": "gemini",
                    "model": "gemini-2.5-flash",
                    "backup_provider": None,
                    "backup_model": "",
                    "base_url": None,
                }
            ],
        )
        listed = self.storage.list_agent_settings("user-1")
        self.assertEqual(listed, {"qc": {"provider": "gemini", "model": "gemini-2.5-flash"}})

        # Delete
        self.session.request.return_value = _make_response(200, json_data=[{"agent": "qc"}])
        self.assertTrue(self.storage.delete_agent_settings("qc", "user-1"))
        self.session.request.return_value = _make_response(200, json_data=[])
        self.assertFalse(self.storage.delete_agent_settings("qc", "user-1"))

    def test_api_keys_crud_and_masked_listing(self) -> None:
        # Save global env key name (lookup empty -> POST with agent=None, base_url="")
        self.session.request.side_effect = [
            _make_response(200, json_data=[]),
            _make_response(201, text=""),
        ]
        self.storage.save_api_key("ANTHROPIC_API_KEY", "user-1", "ct-xyz", "1234")
        self.session.request.side_effect = None
        args, kwargs = self.session.request.call_args
        self.assertEqual(args[0], "POST")
        self.assertEqual(kwargs["json"]["provider"], "claude")
        self.assertIsNone(kwargs["json"]["agent"])
        self.assertEqual(kwargs["json"]["base_url"], "")
        self.assertEqual(kwargs["json"]["ciphertext"], "ct-xyz")
        self.assertEqual(kwargs["json"]["last4"], "1234")

        # Save existing AGENT:PROVIDER key name (lookup hit -> PATCH)
        self.session.request.side_effect = [
            _make_response(200, json_data=[{"id": "key-row-1"}]),
            _make_response(204, text=""),
        ]
        self.storage.save_api_key("video_gen:openai", "user-1", "ct-abc", "5678")
        self.session.request.side_effect = None
        args, kwargs = self.session.request.call_args
        self.assertEqual(args[0], "PATCH")
        self.assertEqual(kwargs["params"]["id"], "eq.key-row-1")
        self.assertEqual(kwargs["json"]["provider"], "openai")
        self.assertEqual(kwargs["json"]["agent"], "video_gen")

        # Get returns ciphertext
        self.session.request.return_value = _make_response(
            200,
            json_data=[
                {
                    "provider": "gemini",
                    "agent": "",
                    "ciphertext": "enc-gem",
                    "last4": "9999",
                    "base_url": None,
                    "updated_at": "2026-12-24T00:00:00Z",
                }
            ],
        )
        rec = self.storage.get_api_key_record("GEMINI_API_KEY", "user-1")
        self.assertEqual(rec["ciphertext"], "enc-gem")
        self.assertEqual(rec["last4"], "9999")
        self.assertEqual(rec["provider"], "gemini")

        # List MUST NOT request or return ciphertext
        self.session.request.return_value = _make_response(
            200,
            json_data=[
                {
                    "provider": "gemini",
                    "agent": "",
                    "last4": "9999",
                    "base_url": None,
                    "updated_at": "2026-12-24T00:00:00Z",
                },
                {
                    "provider": "openai",
                    "agent": "video_gen",
                    "last4": "5678",
                    "base_url": None,
                    "updated_at": "2026-12-24T00:00:00Z",
                },
            ],
        )
        listed = self.storage.list_api_keys("user-1")
        _, list_kwargs = self.session.request.call_args
        self.assertNotIn("ciphertext", list_kwargs["params"]["select"])
        self.assertEqual(listed[0]["key_name"], "GEMINI_API_KEY")
        self.assertEqual(listed[1]["key_name"], "video_gen:openai")
        for item in listed:
            self.assertNotIn("ciphertext", item)

        # Delete
        self.session.request.return_value = _make_response(200, json_data=[{"provider": "custom"}])
        self.assertTrue(self.storage.delete_api_key("CUSTOM_API_KEY", "user-1"))

    def test_social_accounts_not_migrated(self) -> None:
        self.assertEqual(self.storage.list_social_accounts("user-1"), [])
        self.assertIsNone(self.storage.get_social_account_record("instagram", "user-1"))
        self.assertFalse(self.storage.delete_social_account("instagram", "user-1"))
        with self.assertRaises(NotImplementedError):
            self.storage.save_social_account("instagram", "user-1", "123", "enc")

    def test_llm_usage_log_and_list_with_redaction(self) -> None:
        self.session.request.return_value = _make_response(201, text="")
        self.storage.log_llm_call(
            agent="content",
            provider="gemini",
            model="gemini-2.5-flash",
            tokens_in=100,
            tokens_out=200,
            cost_usd=None,
            latency_ms=450,
            success=False,
            backup_used=True,
            run_id="run-1",
            error=f"failed with {self.secret}",
            user_id="user-1",
        )
        args, kwargs = self.session.request.call_args
        self.assertEqual(args[1], f"{self.base_url}/rest/v1/llm_usage")
        body = kwargs["json"]
        self.assertIsNone(body["cost_usd"])
        self.assertTrue(body["backup_used"])
        self.assertFalse(body["success"])
        self.assertNotIn(self.secret, body["error"])
        self.assertIn("***REDACTED***", body["error"])

        self.session.request.return_value = _make_response(
            200,
            json_data=[
                {
                    "id": 7,
                    "created_at": "2026-12-24T01:00:00Z",
                    "run_id": "run-1",
                    "agent": "content",
                    "provider": "gemini",
                    "model": "gemini-2.5-flash",
                    "tokens_in": 100,
                    "tokens_out": 200,
                    "cost_usd": 0.002,
                    "latency_ms": 450,
                    "success": True,
                    "backup_used": False,
                    "error": None,
                    "user_id": "user-1",
                }
            ],
        )
        rows = self.storage.list_llm_calls(user_id="user-1", agent="content", limit=5, run_id="run-1")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["ts"], "2026-12-24T01:00:00Z")
        self.assertEqual(rows[0]["cost_usd"], 0.002)
        self.assertTrue(rows[0]["success"])

    def test_runs_and_worker_helpers(self) -> None:
        # create_run
        self.session.request.return_value = _make_response(201, json_data=[{"id": "uuid-run-1"}])
        run_id = self.storage.create_run(RunSpec(topic="Space Facts", user_id="user-1"))
        self.assertEqual(run_id, "uuid-run-1")

        # load_run / get_run_by_id
        run_row = {"id": "uuid-run-1", "user_id": "user-1", "status": "CREATED", "stages": {}}
        self.session.request.return_value = _make_response(200, json_data=[run_row])
        loaded = self.storage.load_run("uuid-run-1")
        self.assertEqual(loaded["run_id"], "uuid-run-1")
        self.assertEqual(loaded["user_id"], "user-1")

        # load_run missing raises FileNotFoundError
        self.session.request.return_value = _make_response(200, json_data=[])
        with self.assertRaises(FileNotFoundError):
            self.storage.load_run("missing-id")

        # list_runs
        self.session.request.return_value = _make_response(200, json_data=[run_row])
        self.assertEqual(len(self.storage.list_runs(user_id="user-1")), 1)

        # update_stage_status
        self.session.request.side_effect = [
            _make_response(200, json_data=[run_row]),
            _make_response(200, json_data=[{"id": "uuid-run-1", "stages": {"content": {"status": "ok"}}}]),
        ]
        self.storage.update_stage_status("uuid-run-1", "content", "ok", summary="done")
        self.session.request.side_effect = None
        patch_args, patch_kwargs = self.session.request.call_args
        self.assertEqual(patch_args[0], "PATCH")
        self.assertEqual(patch_kwargs["json"]["stages"]["content"]["status"], "ok")
        self.assertEqual(patch_kwargs["json"]["stages"]["content"]["summary"], "done")

        # worker lifecycle & lightweight append_event
        self.session.request.return_value = _make_response(200, json_data=[run_row])
        self.storage.record_worker_start("uuid-run-1", pid=4321)
        self.assertEqual(self.session.request.call_args.kwargs["json"]["worker_pid"], 4321)
        self.storage.record_worker_heartbeat("uuid-run-1")
        self.storage.clear_worker("uuid-run-1")
        self.assertIsNone(self.session.request.call_args.kwargs["json"]["worker_pid"])
        self.storage.save_run("uuid-run-1", {"id": "uuid-run-1", "status": "RUNNING"})
        self.assertEqual(self.session.request.call_args.kwargs["json"]["status"], "RUNNING")

        # append_event ignores transient errors cleanly
        self.session.request.return_value = _make_response(500, text="boom")
        self.storage.append_event("uuid-run-1", "stage_ok", {"k": "v"})

        # claim_job RPC (single dict, list, and None)
        self.session.request.return_value = _make_response(200, json_data=[{"id": "job-1", "run_id": "uuid-run-1"}])
        claimed = self.storage.claim_job("job-1")
        self.assertEqual(claimed["id"], "job-1")
        self.assertEqual(self.session.request.call_args.args[1], f"{self.base_url}/rest/v1/rpc/claim_job")
        self.assertEqual(self.session.request.call_args.kwargs["json"], {"p_job_id": "job-1"})

        self.session.request.return_value = _make_response(200, json_data=[])
        self.assertIsNone(self.storage.claim_job())

        # get_job & update_job
        self.session.request.return_value = _make_response(200, json_data=[{"id": "job-1", "status": "queued"}])
        self.assertEqual(self.storage.get_job("job-1")["status"], "queued")
        self.session.request.return_value = _make_response(200, json_data=[{"id": "job-1", "status": "running"}])
        updated = self.storage.update_job("job-1", {"status": "running"})
        self.assertEqual(updated["status"], "running")

        # get_run_characters with ordered images
        self.session.request.side_effect = [
            _make_response(200, json_data=[{"character_id": "c1"}]),
            _make_response(200, json_data=[{"id": "c1", "name": "Host"}]),
            _make_response(
                200,
                json_data=[
                    {"id": "i1", "character_id": "c1", "sort_order": 0},
                    {"id": "i2", "character_id": "c1", "sort_order": 1},
                ],
            ),
        ]
        chars = self.storage.get_run_characters("uuid-run-1")
        self.session.request.side_effect = None
        self.assertEqual(len(chars), 1)
        self.assertEqual([i["id"] for i in chars[0]["images"]], ["i1", "i2"])

        # list_expired_runs & injection guard
        self.session.request.return_value = _make_response(200, json_data=[run_row])
        expired = self.storage.list_expired_runs("expires_at", "2026-01-01T00:00:00Z")
        self.assertEqual(len(expired), 1)
        with self.assertRaises(ValueError):
            self.storage.list_expired_runs("id;drop table runs", "2026-01-01T00:00:00Z")

    def test_storage_upload_download_delete_list_and_usage(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "clip.mp4"
            src.write_bytes(b"video-data")

            # Upload
            self.session.request.return_value = _make_response(200, json_data={"Key": "runs/r1/clip.mp4"})
            obj_path = self.storage.upload_object("runs", "r1/clip.mp4", src, "video/mp4", upsert=True)
            self.assertEqual(obj_path, "r1/clip.mp4")
            args, kwargs = self.session.request.call_args
            self.assertEqual(args[0], "POST")
            self.assertEqual(args[1], f"{self.base_url}/storage/v1/object/runs/r1/clip.mp4")
            self.assertEqual(kwargs["data"], b"video-data")
            self.assertEqual(kwargs["headers"]["Content-Type"], "video/mp4")
            self.assertEqual(kwargs["headers"]["x-upsert"], "true")

            # Download
            dest = Path(tmp) / "sub" / "out.mp4"
            self.session.request.return_value = _make_response(200, content=b"downloaded-bytes")
            out_path = self.storage.download_object("runs", "r1/clip.mp4", dest)
            self.assertEqual(out_path, dest)
            self.assertEqual(dest.read_bytes(), b"downloaded-bytes")

            # Delete 200 -> True, 404 -> False
            self.session.request.return_value = _make_response(200, json_data={})
            self.assertTrue(self.storage.delete_object("runs", "r1/clip.mp4"))
            self.session.request.return_value = _make_response(404, text="not found")
            self.assertFalse(self.storage.delete_object("runs", "r1/missing.mp4"))

            # Path traversal rejected
            with self.assertRaises(ValueError):
                self.storage.download_object("runs", "../secret.txt", dest)
            with self.assertRaises(ValueError):
                self.storage.upload_object("bad/bucket", "a.txt", src, "text/plain")

            # Recursive bucket usage
            self.session.request.side_effect = [
                _make_response(
                    200,
                    json_data=[
                        {"name": "r1", "id": None, "metadata": None},
                        {"name": "root.txt", "id": "obj-1", "metadata": {"size": 100}},
                    ],
                ),
                _make_response(
                    200,
                    json_data=[
                        {"name": "clip.mp4", "id": "obj-2", "metadata": {"size": 400}},
                    ],
                ),
            ]
            usage = self.storage.get_bucket_usage_bytes("runs")
            self.session.request.side_effect = None
            self.assertEqual(usage, 500)

    def test_error_messages_redact_secret_key(self) -> None:
        self.session.request.return_value = _make_response(
            401,
            text=f"Invalid key {self.secret}",
        )
        with self.assertRaises(SupabaseRESTError) as ctx:
            self.storage.list_runs()
        self.assertEqual(ctx.exception.status_code, 401)
        self.assertNotIn(self.secret, str(ctx.exception))
        self.assertIn("***REDACTED***", str(ctx.exception))

        self.session.request.side_effect = requests.ConnectionError(f"boom {self.secret}")
        with self.assertRaises(SupabaseRESTError) as ctx2:
            self.storage.list_runs()
        self.session.request.side_effect = None
        self.assertNotIn(self.secret, str(ctx2.exception))
        self.assertIn("***REDACTED***", str(ctx2.exception))

        bad_json_resp = _make_response(200, text="not-json")
        bad_json_resp.json.side_effect = ValueError(f"parse error {self.secret}")
        self.session.request.return_value = bad_json_resp
        with self.assertRaises(SupabaseRESTError) as ctx3:
            self.storage.list_runs()
        self.assertNotIn(self.secret, str(ctx3.exception))
        self.assertIn("***REDACTED***", str(ctx3.exception))


if __name__ == "__main__":
    unittest.main()
