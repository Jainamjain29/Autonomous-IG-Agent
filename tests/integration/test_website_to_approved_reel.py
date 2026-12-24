"""Offline end-to-end test: website button -> worker -> multi-character Reel -> approved.

Covers PROMPT 6 #9 and Multi-Character Addition #7/#8:
- In-memory mock Supabase backend matching 0002_engine.sql (tables + private buckets)
- 2 characters with 3 distinct PNG images each (Front, Happy, Pointing / Front, Thinking, Side)
- Real ContentAgent -> VideoGenAgent (ai_code with real headless Chromium) -> SyncMergeAgent
  (audible fake TTS + FakeTranscriber) -> QCAgent (real ffprobe/ffmpeg checks)
- Scene 1 uses both characters (Maya Happy + Zeno Pointing), Scene 2 uses only Maya (Front),
  Scene 3 uses NO characters (verifying no unrequested character appears)
- scripts/worker.py claims job, loads frozen character_snapshot, downloads images from mock
  uploads bucket, runs pipeline as owner user_id, uploads MP4 + thumbnail + work archive,
  sets retention dates (+7d work, +30d video), and records video_sha256
- Simulates approval hash computation over video_sha256 + text and marks run APPROVED
- Optional env SAVE_MULTI_CHAR_FRAME writes one frame from Scene 1 showing both characters
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union
from unittest.mock import patch

import imageio_ffmpeg
from PIL import Image, ImageDraw

from agents.content.agent import ContentAgent
from agents.qc.agent import QCAgent
from agents.sync_merge.agent import SyncMergeAgent
from agents.sync_merge.subtitles import FakeTranscriber
from agents.video_gen.agent import VideoGenAgent
from agents.video_gen.providers import ai_code as ai_code_mod
from core.registry import clear_registry, register_agent
from core.storage import StorageBackend
from scripts import worker
from tests.integration.test_e2e_pipeline import AudibleFakeTTSProvider


def _make_character_png(
    dest: Path,
    *,
    name: str,
    pose: str,
    bg_rgb: Tuple[int, int, int],
    accent_rgb: Tuple[int, int, int],
    size: Tuple[int, int] = (320, 420),
) -> bytes:
    """Create a crisp transparent PNG mascot illustration with pose cue."""
    img = Image.new("RGBA", size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    w, h = size
    # Body capsule
    draw.rounded_rectangle(
        (w // 2 - 72, 165, w // 2 + 72, h - 30),
        radius=48,
        fill=(*bg_rgb, 255),
        outline=(255, 255, 255, 235),
        width=6,
    )
    # Head circle
    draw.ellipse(
        (w // 2 - 68, 30, w // 2 + 68, 166),
        fill=(*accent_rgb, 255),
        outline=(255, 255, 255, 240),
        width=6,
    )
    # Eyes & expression based on pose
    draw.ellipse((w // 2 - 30, 82, w // 2 - 12, 100), fill=(18, 22, 33, 255))
    draw.ellipse((w // 2 + 12, 82, w // 2 + 30, 100), fill=(18, 22, 33, 255))
    if pose.lower() in ("happy", "pointing"):
        draw.arc((w // 2 - 28, 102, w // 2 + 28, 138), start=15, end=165, fill=(18, 22, 33, 255), width=6)
    elif pose.lower() == "thinking":
        draw.line((w // 2 - 18, 122, w // 2 + 20, 114), fill=(18, 22, 33, 255), width=6)
    else:
        draw.line((w // 2 - 22, 120, w // 2 + 22, 120), fill=(18, 22, 33, 255), width=6)
    # Accent badge inside chest showing name initial + pose
    draw.rounded_rectangle(
        (w // 2 - 54, 235, w // 2 + 54, 305),
        radius=16,
        fill=(18, 22, 33, 215),
    )
    draw.text((w // 2 - 36, 250), f"{name[:5]}", fill=(255, 255, 255, 255))
    draw.text((w // 2 - 36, 272), f"{pose[:7]}", fill=(255, 220, 120, 255))
    if pose.lower() == "pointing":
        # Raised pointing hand
        draw.rounded_rectangle((w // 2 + 72, 155, w // 2 + 128, 195), radius=18, fill=(*accent_rgb, 255), outline=(255, 255, 255, 235), width=4)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    data = buf.getvalue()
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data)
    return data


class MockSupabaseBackend(StorageBackend):
    """In-memory mock Supabase DB + Storage implementing the worker contract."""

    def __init__(self) -> None:
        self.runs: Dict[str, Dict[str, Any]] = {}
        self.jobs: Dict[str, Dict[str, Any]] = {}
        self.agent_settings: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self.api_keys: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self.llm_calls: List[Dict[str, Any]] = []
        self.objects: Dict[Tuple[str, str], bytes] = {}
        self.claimed_jobs: set[str] = set()

    # StorageBackend required methods
    def save_agent_settings(self, agent: str, user_id: str, config: Dict[str, Any]) -> None:
        self.agent_settings[(user_id, agent)] = dict(config)

    def get_agent_settings(self, agent: str, user_id: str) -> Optional[Dict[str, Any]]:
        val = self.agent_settings.get((user_id, agent))
        return dict(val) if val else None

    def delete_agent_settings(self, agent: str, user_id: str) -> bool:
        return self.agent_settings.pop((user_id, agent), None) is not None

    def list_agent_settings(self, user_id: str) -> Dict[str, Dict[str, Any]]:
        return {a: dict(cfg) for (u, a), cfg in self.agent_settings.items() if u == user_id}

    def save_api_key(self, key_name: str, user_id: str, ciphertext: str, last4: str) -> None:
        self.api_keys[(user_id, key_name)] = {"key_name": key_name, "ciphertext": ciphertext, "last4": last4}

    def get_api_key_record(self, key_name: str, user_id: str) -> Optional[Dict[str, Any]]:
        return self.api_keys.get((user_id, key_name))

    def delete_api_key(self, key_name: str, user_id: str) -> bool:
        return self.api_keys.pop((user_id, key_name), None) is not None

    def list_api_keys(self, user_id: str) -> List[Dict[str, Any]]:
        return [{"key_name": k["key_name"], "last4": k["last4"]} for (u, _), k in self.api_keys.items() if u == user_id]

    def save_social_account(self, *args: Any, **kwargs: Any) -> None:
        raise NotImplementedError

    def get_social_account_record(self, platform: str, user_id: str) -> Optional[Dict[str, Any]]:
        return None

    def delete_social_account(self, platform: str, user_id: str) -> bool:
        return False

    def list_social_accounts(self, user_id: str) -> List[Dict[str, Any]]:
        return []

    def log_llm_call(self, agent: str, provider: str, model: str, tokens_in: int, tokens_out: int,
                     cost_usd: Optional[float], latency_ms: int, success: bool,
                     backup_used: bool = False, run_id: Optional[str] = None,
                     error: Optional[str] = None, user_id: str = "local") -> None:
        self.llm_calls.append({
            "user_id": user_id,
            "run_id": run_id,
            "agent": agent,
            "provider": provider,
            "model": model,
            "tokens_in": tokens_in,
            "tokens_out": tokens_out,
            "cost_usd": cost_usd,
            "latency_ms": latency_ms,
            "success": success,
            "backup_used": backup_used,
            "error": error or "",
        })

    def list_llm_calls(self, user_id: str = "local", agent: Optional[str] = None,
                       limit: int = 10, run_id: Optional[str] = None) -> List[Dict[str, Any]]:
        return [c for c in self.llm_calls if c["user_id"] == user_id][-limit:]

    # Local runfolder methods are proxied by worker.py, so these are unused in this test
    def create_run(self, spec: Any, base_dir: Any = None) -> str:
        raise NotImplementedError

    def load_run(self, run_id_or_dir: Any, base_dir: Any = None) -> Dict[str, Any]:
        raise NotImplementedError

    def save_run(self, run_dir: Any, run_data: Dict[str, Any]) -> None:
        raise NotImplementedError

    def list_runs(self, base_dir: Any = None, user_id: Optional[str] = None) -> List[Dict[str, Any]]:
        return list(self.runs.values())

    def update_stage_status(self, *args: Any, **kwargs: Any) -> None:
        raise NotImplementedError

    def record_worker_start(self, *args: Any, **kwargs: Any) -> None:
        raise NotImplementedError

    def record_worker_heartbeat(self, *args: Any, **kwargs: Any) -> None:
        raise NotImplementedError

    def clear_worker(self, *args: Any, **kwargs: Any) -> None:
        raise NotImplementedError

    def append_event(self, *args: Any, **kwargs: Any) -> None:
        pass

    # Supabase worker helper methods
    def claim_job(self, job_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        if not job_id or job_id not in self.jobs or job_id in self.claimed_jobs:
            return None
        job = self.jobs[job_id]
        if job.get("status") != "queued":
            return None
        self.claimed_jobs.add(job_id)
        job["status"] = "running"
        job["attempts"] = int(job.get("attempts", 0)) + 1
        job["heartbeat_at"] = datetime.now(timezone.utc).isoformat()
        return dict(job)

    def get_job(self, job_id: str) -> Optional[Dict[str, Any]]:
        val = self.jobs.get(job_id)
        return dict(val) if val else None

    def update_job(self, job_id: str, patch: Dict[str, Any]) -> Dict[str, Any]:
        self.jobs[job_id].update(patch)
        return dict(self.jobs[job_id])

    def get_run_by_id(self, run_id: str) -> Optional[Dict[str, Any]]:
        val = self.runs.get(run_id)
        return dict(val) if val else None

    def patch_run(self, run_id: str, patch: Dict[str, Any]) -> Dict[str, Any]:
        self.runs[run_id].update(patch)
        return dict(self.runs[run_id])

    def get_run_characters(self, run_id: str) -> List[Dict[str, Any]]:
        return list(self.runs.get(run_id, {}).get("character_snapshot", []))

    def list_expired_runs(self, field: str, cutoff_iso: str) -> List[Dict[str, Any]]:
        return []

    def download_object(self, bucket: str, path: str, dest: Union[str, Path]) -> Path:
        key = (bucket, path)
        if key not in self.objects:
            raise FileNotFoundError(f"Object not found in {bucket}: {path}")
        dest_path = Path(dest)
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        dest_path.write_bytes(self.objects[key])
        return dest_path

    def upload_object(self, bucket: str, path: str, src: Union[str, Path],
                      content_type: str, upsert: bool = True) -> str:
        self.objects[(bucket, path)] = Path(src).read_bytes()
        return path

    def delete_object(self, bucket: str, path: str) -> bool:
        return self.objects.pop((bucket, path), None) is not None

    def list_objects(self, bucket: str, prefix: str = "") -> List[Dict[str, Any]]:
        return [{"name": p} for (b, p) in self.objects if b == bucket and p.startswith(prefix)]

    def get_bucket_usage_bytes(self, bucket: str) -> int:
        return sum(len(v) for (b, _), v in self.objects.items() if b == bucket)


def _compute_approval_hash(run: Dict[str, Any]) -> str:
    qc = run.get("qc_report") or {}
    payload = {
        "video_path": run.get("video_path", ""),
        "video_sha256": qc.get("video_sha256", ""),
        "title": run.get("title", ""),
        "caption": run.get("caption", ""),
        "hashtags": list(run.get("hashtags", [])),
        "script_result": run.get("script_result", ""),
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _playwright_available() -> bool:
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            b = p.chromium.launch(headless=True)
            b.close()
        return True
    except Exception:
        return False


def _dual_char_html(char_tokens: List[str], headline: str, bg: str) -> str:
    slots = ""
    if len(char_tokens) == 2:
        slots = f"""
  <div style="position:absolute;left:95px;top:380px;width:360px;height:520px;transform-origin:center bottom;animation:bobA 2s ease-in-out infinite;">
    {char_tokens[0]}
  </div>
  <div style="position:absolute;left:505px;top:380px;width:360px;height:520px;transform-origin:center bottom;animation:bobB 2s ease-in-out infinite;">
    {char_tokens[1]}
  </div>"""
    elif len(char_tokens) == 1:
        slots = f"""
  <div style="position:absolute;left:300px;top:370px;width:380px;height:540px;transform-origin:center bottom;animation:bobA 2s ease-in-out infinite;">
    {char_tokens[0]}
  </div>"""
    else:
        slots = """
  <div data-role="subject" style="position:absolute;left:220px;top:400px;width:540px;height:420px;border-radius:36px;background:linear-gradient(135deg,#ff7b54,#ffd56b);animation:pulseBox 2s ease-in-out infinite;"></div>"""

    return f"""<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<style>
  html,body{{margin:0;padding:0;width:1080px;height:1920px;overflow:hidden;background:{bg};font-family:sans-serif;}}
  @keyframes bobA{{0%,100%{{transform:translateY(0) rotate(-1deg);}}50%{{transform:translateY(-22px) rotate(1.5deg);}}}}
  @keyframes bobB{{0%,100%{{transform:translateY(-14px) rotate(1deg);}}50%{{transform:translateY(10px) rotate(-1.5deg);}}}}
  @keyframes pulseBox{{0%,100%{{transform:scale(0.96);}}50%{{transform:scale(1.04);}}}}
  .title{{position:absolute;left:90px;top:285px;width:820px;text-align:center;color:#f8f5ef;font-size:68px;font-weight:800;letter-spacing:-0.02em;}}
</style>
</head>
<body>
  <div data-role="background" style="position:absolute;inset:0;background:radial-gradient(circle at 50% 35%,rgba(255,140,90,0.28),transparent 60%),{bg};"></div>
  <div class="title">{headline}</div>
  {slots}
  <script>
    window.renderFrame = function(t) {{
      document.getAnimations().forEach(function(a) {{
        a.pause();
        a.currentTime = t * 1000;
      }});
    }};
    window.renderFrame(0);
  </script>
</body>
</html>"""


class TestWebsiteToApprovedReelE2E(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="e2e_web_multi_"))
        clear_registry()

    def tearDown(self) -> None:
        clear_registry()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_two_characters_three_images_each_from_website_to_approved(self) -> None:
        if not _playwright_available():
            self.skipTest("Playwright Chromium is not available")

        owner_id = "user-uuid-alice-1234"
        run_id = "run-uuid-multi-0001"
        job_id = "job-uuid-multi-0001"
        storage = MockSupabaseBackend()

        # Upload 2 characters x 3 distinct PNG images into Alice's private uploads folder
        maya_imgs = []
        for idx, (label, bg, accent) in enumerate([
            ("Front", (232, 93, 63), (255, 224, 196)),
            ("Happy", (240, 120, 60), (255, 232, 204)),
            ("Pointing", (215, 72, 56), (255, 218, 190)),
        ]):
            p = self.tmp / f"maya_{label.lower()}.png"
            data = _make_character_png(p, name="Maya", pose=label, bg_rgb=bg, accent_rgb=accent)
            obj_path = f"{owner_id}/characters/maya/{label.lower()}.png"
            storage.objects[("uploads", obj_path)] = data
            maya_imgs.append({"id": f"m{idx}", "label": label, "storage_path": obj_path, "sort_order": idx, "mime_type": "image/png"})

        zeno_imgs = []
        for idx, (label, bg, accent) in enumerate([
            ("Front", (56, 132, 214), (212, 232, 255)),
            ("Thinking", (64, 108, 196), (220, 230, 255)),
            ("Side", (48, 152, 188), (208, 240, 252)),
        ]):
            p = self.tmp / f"zeno_{label.lower()}.png"
            data = _make_character_png(p, name="Zeno", pose=label, bg_rgb=bg, accent_rgb=accent)
            obj_path = f"{owner_id}/characters/zeno/{label.lower()}.png"
            storage.objects[("uploads", obj_path)] = data
            zeno_imgs.append({"id": f"z{idx}", "label": label, "storage_path": obj_path, "sort_order": idx, "mime_type": "image/png"})

        character_snapshot = [
            {"id": "maya", "name": "Maya", "description": "Coral host mascot.", "sort_order": 0, "images": maya_imgs},
            {"id": "zeno", "name": "Zeno", "description": "Blue builder robot.", "sort_order": 1, "images": zeno_imgs},
        ]

        # Secret topic string to verify public Actions logs never print it
        secret_topic = "ULTRA_SECRET_TOPIC_NEVER_LOG_9876"
        storage.runs[run_id] = {
            "id": run_id,
            "user_id": owner_id,
            "mode": "topic",
            "topic": secret_topic,
            "script": "",
            "character_description": "",
            "platforms": ["instagram"],
            "video_engine": "ai_code",
            "voice": "en-IN-PrabhatNeural",
            "status": "QUEUED",
            "character_snapshot": character_snapshot,
        }
        storage.jobs[job_id] = {
            "id": job_id,
            "user_id": owner_id,
            "run_id": run_id,
            "type": "make_reel",
            "status": "queued",
            "attempts": 0,
        }

        s1 = "Maya and Zeno team up today to turn one simple creator idea into a sharp vertical Reel now."
        s2 = "First Maya sharpens the opening hook and cuts every filler word so mobile viewers grasp the core message."
        s3 = "Next Zeno connects the audio, captions, and visual scenes automatically while keeping each character pose consistent on screen."
        s4 = "Finally smart automated checks confirm quality before you approve so your team saves hours of editing every week."
        plan_json = {
            "title": "Maya and Zeno Build",
            "topic": secret_topic,
            "hook": s1,
            "script": f"{s1} {s2} {s3} {s4}",
            "caption": (
                "Maya and Zeno turn one idea into a polished Reel.\n\n"
                "Maya plans the hook, Zeno builds the engine, and your workflow finishes cleanly."
            ),
            "hashtags": ["#AIReels", "#CreatorTools", "#StreamOvate", "#Automation"],
            "platform_text": {
                "instagram": {
                    "caption": (
                        "Maya and Zeno turn one idea into a polished Reel.\n\n"
                        "Maya plans the hook, Zeno builds the engine, and your workflow finishes cleanly."
                    ),
                },
                "youtube": {
                    "title": "Maya and Zeno Build a Reel Fast",
                    "description": "Two mascots show how fast automated video workflows can be.",
                },
            },
            "scenes": [
                {
                    "id": 1,
                    "narration": s1,
                    "visual_prompt": "Maya happy and Zeno thinking together.",
                    "on_screen_text": "TEAM WORK",
                    "duration_hint_s": 9.0,
                    "characters": [
                        {"id": "maya", "image_label": "Happy"},
                        {"id": "zeno", "image_label": "Thinking"},
                    ],
                },
                {
                    "id": 2,
                    "narration": s2,
                    "visual_prompt": "Maya front view explaining clearly.",
                    "on_screen_text": "CLEAR HOOK",
                    "duration_hint_s": 9.0,
                    "characters": [{"id": "maya", "image_label": "Front"}],
                },
                {
                    "id": 3,
                    "narration": s3,
                    "visual_prompt": "Zeno side view building blocks.",
                    "on_screen_text": "AUTO BUILD",
                    "duration_hint_s": 9.0,
                    "characters": [{"id": "zeno", "image_label": "Side"}],
                },
                {
                    "id": 4,
                    "narration": s4,
                    "visual_prompt": "Clean gradient card highlighting speed.",
                    "on_screen_text": "SAVE HOURS",
                    "duration_hint_s": 9.0,
                    "characters": [],
                },
            ],
        }

        design_kit_json = {
            "palette": {"bg": "#151821", "primary": "#ff7b54", "secondary": "#3a86ff", "text": "#f8f5ef"},
            "fonts": ["sans-serif"],
            "background_style": "dark radial glow",
            "line_weight": "6px",
            "lighting": "soft top light",
        }

        html_by_scene = {
            1: _dual_char_html(["{{CHAR_MAYA}}", "{{CHAR_ZENO}}"], "TEAM WORK", "#151821"),
            2: _dual_char_html(["{{CHAR_MAYA}}"], "CLEAR HOOK", "#1b2030"),
            3: _dual_char_html(["{{CHAR_ZENO}}"], "AUTO BUILD", "#16202e"),
            4: _dual_char_html([], "SAVE HOURS", "#18222a"),
        }

        from core.llm.gateway import LLMResponse

        import re as _re
        import threading as _threading

        class _ScriptedLLM:
            def complete(self, agent: str, messages: List[Dict[str, Any]], **kwargs: Any) -> LLMResponse:
                if agent == "content":
                    return LLMResponse(
                        text=json.dumps(plan_json),
                        data=plan_json,
                        model="fake-content",
                        provider="fake",
                        tokens_in=20,
                        tokens_out=60,
                        cost_usd=0.0,
                        latency_ms=5,
                        backup_used=False,
                    )
                combined = "\n".join(str(m.get("content", "")) for m in messages)
                if "generate the design kit json" in combined.lower():
                    return LLMResponse(
                        text=json.dumps(design_kit_json),
                        data=design_kit_json,
                        model="fake-video",
                        provider="fake",
                        tokens_in=20,
                        tokens_out=40,
                        cost_usd=0.0,
                        latency_ms=5,
                        backup_used=False,
                    )
                m = _re.search(r"Scene\s*(\d+)", combined, _re.IGNORECASE)
                if m and int(m.group(1)) in html_by_scene:
                    sid = int(m.group(1))
                elif "AUTO BUILD" in combined or "Zeno connects" in combined:
                    sid = 3
                elif "CLEAR HOOK" in combined or "First Maya" in combined:
                    sid = 2
                elif "SAVE HOURS" in combined or "Finally smart" in combined:
                    sid = 4
                else:
                    sid = 1
                payload = {"html": html_by_scene[sid]}
                return LLMResponse(
                    text=json.dumps(payload),
                    data=payload,
                    model="fake-video",
                    provider="fake",
                    tokens_in=20,
                    tokens_out=80,
                    cost_usd=0.0,
                    latency_ms=5,
                    backup_used=False,
                )

        scripted_llm = _ScriptedLLM()

        # Track which exact character images were embedded into each scene HTML (thread-safe)
        spy_lock = _threading.Lock()
        embedded_by_title: Dict[str, str] = {}
        orig_apply = ai_code_mod.apply_character_tokens

        def _spy_apply(html: str, *args: Any, **kwargs: Any) -> str:
            out = orig_apply(html, *args, **kwargs)
            with spy_lock:
                for marker in ("TEAM WORK", "CLEAR HOOK", "AUTO BUILD", "SAVE HOURS"):
                    if marker in out:
                        embedded_by_title[marker] = out
            return out

        register_agent("content", ContentAgent(provider="fake"))
        register_agent("video_gen", VideoGenAgent())
        register_agent("sync_merge", SyncMergeAgent(
            tts_provider=AudibleFakeTTSProvider(fixed_duration_s=8.0),
            transcriber_provider=FakeTranscriber(),
        ))
        register_agent("qc", QCAgent())

        out_buf = io.StringIO()
        err_buf = io.StringIO()
        with (
            patch("core.llm.complete", scripted_llm.complete),
            patch("core.llm.gateway.complete", scripted_llm.complete),
            patch("agents.video_gen.providers.ai_code.complete", scripted_llm.complete),
            patch("agents.video_gen.providers.ai_code.apply_character_tokens", side_effect=_spy_apply),
            patch.dict(os.environ, {"IG_AGENT_DISABLE_DOTENV": "1"}, clear=False),
            redirect_stdout(out_buf),
            redirect_stderr(err_buf),
        ):
            rc = worker.run_worker(job_id, storage=storage)

        self.assertEqual(rc, 0, msg=f"Worker returned {rc}; job={storage.jobs[job_id]}; run={storage.runs[run_id]}")

        run = storage.runs[run_id]
        job = storage.jobs[job_id]
        self.assertEqual(job["status"], "succeeded")
        self.assertEqual(run["status"], "PENDING_APPROVAL")
        self.assertTrue(run["video_path"].endswith("reel.mp4"))
        self.assertTrue(run["thumbnail_path"].endswith("thumb.jpg"))
        self.assertTrue(run["work_path"].endswith("work.tar.gz"))
        self.assertTrue(run.get("work_expires_at"))
        self.assertTrue(run.get("video_expires_at"))
        self.assertTrue((run.get("qc_report") or {}).get("passed"), msg=run.get("qc_report"))
        self.assertTrue((run.get("qc_report") or {}).get("video_sha256"))

        # Verify uploaded objects exist in mock private buckets
        self.assertIn(("reels", run["video_path"]), storage.objects)
        self.assertIn(("reels", run["thumbnail_path"]), storage.objects)
        self.assertIn(("work", run["work_path"]), storage.objects)

        # Verify public Actions logs never leaked topic/script/caption/email
        combined_logs = out_buf.getvalue() + err_buf.getvalue()
        self.assertNotIn(secret_topic, combined_logs)
        self.assertNotIn("Maya and Zeno team up today", combined_logs)
        self.assertNotIn("data:image/png;base64", combined_logs)

        # Verify right image was embedded in each scene (and none in scene 4)
        self.assertEqual(set(embedded_by_title.keys()), {"TEAM WORK", "CLEAR HOOK", "AUTO BUILD", "SAVE HOURS"})
        self.assertIn('data-character-id="maya"', embedded_by_title["TEAM WORK"])
        self.assertIn('data-character-id="zeno"', embedded_by_title["TEAM WORK"])
        self.assertIn('data-character-id="maya"', embedded_by_title["CLEAR HOOK"])
        self.assertNotIn('data-character-id="zeno"', embedded_by_title["CLEAR HOOK"])
        self.assertIn('data-character-id="zeno"', embedded_by_title["AUTO BUILD"])
        self.assertNotIn('data-character-id="maya"', embedded_by_title["AUTO BUILD"])
        self.assertNotIn('data-role="character"', embedded_by_title["SAVE HOURS"])

        # Optionally extract Scene 1 mid-frame showing BOTH characters
        save_frame = os.getenv("SAVE_MULTI_CHAR_FRAME")
        if save_frame:
            mp4_path = self.tmp / "reel.mp4"
            mp4_path.write_bytes(storage.objects[("reels", run["video_path"])])
            ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
            subprocess.run(
                [ffmpeg_exe, "-y", "-ss", "2.0", "-i", str(mp4_path), "-frames:v", "1", save_frame],
                check=True,
                capture_output=True,
            )
            self.assertTrue(Path(save_frame).is_file())

        # Simulate Netlify approve-run endpoint computing SHA-256 approval hash
        approval_hash = _compute_approval_hash(run)
        storage.patch_run(run_id, {
            "status": "APPROVED",
            "approval_hash": approval_hash,
            "approved_at": datetime.now(timezone.utc).isoformat(),
        })
        approved = storage.get_run_by_id(run_id)
        self.assertEqual(approved["status"], "APPROVED")
        self.assertEqual(len(approved["approval_hash"]), 64)


if __name__ == "__main__":
    unittest.main()
