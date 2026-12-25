"""Tests for HTML rendering sandbox (Playwright/Chromium) and conditional Supabase PATCH helpers."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from typing import Dict, List, Set
from unittest import mock

from playwright.sync_api import sync_playwright

import agents.video_gen.providers.ai_code as ai_code_module
from agents.video_gen.providers.ai_code import (
    AICodeProvider,
    _create_sandboxed_context_and_page,
    _is_allowed_scene_url,
    _minimal_chromium_env,
    check_scene_layout,
)
from core.storage.supabase_rest import SupabaseRESTStorage

SECRET_CANARY = "TOP_SECRET_CANARY_4242"

FAKE_SECRET_ENV = {
    "SUPABASE_URL": "https://fake-project.supabase.co",
    "SUPABASE_SECRET_KEY": "sb_secret_fake_canary_123",
    "SETTINGS_MASTER_KEY": "master_key_fake_canary_456",
    "GEMINI_API_KEY": "gemini_fake_canary_789",
    "OPENAI_API_KEY": "sk-openai-fake-canary-012",
    "GITHUB_DISPATCH_TOKEN": "ghp_fake_canary_345",
    "META_ACCESS_TOKEN": "meta_fake_canary_678",
}


def _collect_chromium_pids() -> Set[int]:
    """Return PIDs of currently running Chromium processes visible in /proc."""
    pids: Set[int] = set()
    proc_dir = Path("/proc")
    if not proc_dir.is_dir():
        return pids
    for entry in proc_dir.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            cmdline = (entry / "cmdline").read_text(encoding="utf-8", errors="ignore").lower()
        except OSError:
            continue
        if any(marker in cmdline for marker in ("chrome", "chromium", "headless_shell")):
            pids.add(int(entry.name))
    return pids


def _read_proc_env(pid: int) -> Dict[str, str]:
    """Read /proc/<pid>/environ into a dict."""
    raw = (Path("/proc") / str(pid) / "environ").read_bytes()
    env: Dict[str, str] = {}
    for item in raw.split(b"\x00"):
        if not item or b"=" not in item:
            continue
        k, v = item.split(b"=", 1)
        env[k.decode("utf-8", errors="replace")] = v.decode("utf-8", errors="replace")
    return env


def _build_exfil_scene_html(secret_uri: str) -> str:
    return f"""<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<style>
  html, body {{
    margin: 0; padding: 0; width: 1080px; height: 1920px;
    background: #101420; overflow: hidden;
  }}
  #box {{
    position: absolute; left: 200px; top: 400px;
    width: 300px; height: 300px; background: #4f8cff;
  }}
</style>
</head>
<body>
  <div id="box" data-role="subject"></div>
  <iframe id="leak" src="{secret_uri}" style="width:10px;height:10px;border:0;"></iframe>
  <script>
    window.__probe = {{ fetchText: null, fetchError: null, iframeText: null, iframeError: null }};
    window.__probeDone = (async () => {{
      try {{
        const r = await fetch("{secret_uri}");
        window.__probe.fetchText = await r.text();
      }} catch (e) {{
        window.__probe.fetchError = String(e);
      }}
      await new Promise((resolve) => setTimeout(resolve, 150));
      try {{
        const f = document.getElementById("leak");
        const doc = f.contentDocument || (f.contentWindow && f.contentWindow.document);
        window.__probe.iframeText = doc && doc.body ? (doc.body.innerText || doc.body.textContent || "") : "";
      }} catch (e) {{
        window.__probe.iframeError = String(e);
      }}
      return window.__probe;
    }})();
    window.renderFrame = function(t) {{
      const box = document.getElementById("box");
      box.style.transform = "translateX(" + (Math.sin(t * 2.5) * 120) + "px)";
    }};
    window.renderFrame(0);
  </script>
</body>
</html>"""


class TestMinimalChromiumEnv(unittest.TestCase):
    def test_excludes_secrets_and_allows_runtime_vars(self):
        base = {
            "PATH": "/usr/bin:/bin",
            "HOME": "/home/tester",
            "LANG": "en_US.UTF-8",
            "TMPDIR": "/tmp",
            "DISPLAY": ":99",
            "PLAYWRIGHT_BROWSERS_PATH": "/ms-playwright",
            "IG_ACCESS_TOKEN": "ig_secret_value",
            "CUSTOM_SECRET_VAR": "oops",
            "MY_API_KEY": "oops",
            "OAUTH_FLAG": "oops",
            "DB_PASSWORD": "oops",
            "AWS_CREDENTIAL_FILE": "oops",
            "RANDOM_UNLISTED_VAR": "drop_me",
            **FAKE_SECRET_ENV,
        }
        sanitized = _minimal_chromium_env(base)
        self.assertEqual(sanitized["PATH"], "/usr/bin:/bin")
        self.assertEqual(sanitized["HOME"], "/home/tester")
        self.assertEqual(sanitized["LANG"], "en_US.UTF-8")
        self.assertEqual(sanitized["TMPDIR"], "/tmp")
        self.assertEqual(sanitized["DISPLAY"], ":99")
        self.assertEqual(sanitized["PLAYWRIGHT_BROWSERS_PATH"], "/ms-playwright")

        for forbidden_key in (
            *FAKE_SECRET_ENV.keys(),
            "IG_ACCESS_TOKEN",
            "CUSTOM_SECRET_VAR",
            "MY_API_KEY",
            "OAUTH_FLAG",
            "DB_PASSWORD",
            "AWS_CREDENTIAL_FILE",
            "RANDOM_UNLISTED_VAR",
        ):
            self.assertNotIn(forbidden_key, sanitized)

    def test_excludes_secrets_from_os_environ_by_default(self):
        with mock.patch.dict(os.environ, FAKE_SECRET_ENV, clear=False):
            sanitized = _minimal_chromium_env()
        for key in FAKE_SECRET_ENV:
            self.assertNotIn(key, sanitized)

    def test_real_chromium_process_env_excludes_secrets(self):
        if not Path("/proc").is_dir():
            self.skipTest("/proc not available on this OS")

        with tempfile.TemporaryDirectory() as tmp_dir:
            scene_path = Path(tmp_dir) / "env_scene.html"
            scene_path.write_text("<html><body><script>window.renderFrame=()=>{};</script></body></html>", encoding="utf-8")

            with mock.patch.dict(os.environ, FAKE_SECRET_ENV, clear=False):
                before_pids = _collect_chromium_pids()
                with sync_playwright() as p:
                    browser = p.chromium.launch(headless=True, env=_minimal_chromium_env())
                    try:
                        context, page = _create_sandboxed_context_and_page(
                            browser,
                            scene_path,
                            viewport={"width": 320, "height": 240},
                        )
                        try:
                            page.goto(scene_path.resolve().as_uri(), wait_until="load", timeout=15000)
                            new_pids = _collect_chromium_pids() - before_pids
                            self.assertTrue(
                                new_pids,
                                "Expected at least one newly spawned Chromium process to inspect in /proc",
                            )
                            checked = 0
                            for pid in new_pids:
                                try:
                                    proc_env = _read_proc_env(pid)
                                except OSError:
                                    continue
                                checked += 1
                                for secret_name, secret_val in FAKE_SECRET_ENV.items():
                                    self.assertNotIn(
                                        secret_name,
                                        proc_env,
                                        f"Secret env var {secret_name} leaked into Chromium PID {pid}",
                                    )
                                    self.assertNotIn(
                                        secret_val,
                                        proc_env.values(),
                                        f"Secret value for {secret_name} leaked into Chromium PID {pid}",
                                    )
                            self.assertGreater(checked, 0, "Could not read /proc/<pid>/environ for any Chromium process")
                        finally:
                            context.close()
                    finally:
                        browser.close()


class TestIsAllowedSceneUrl(unittest.TestCase):
    def test_allows_exact_scene_data_and_about_blank(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            scene_path = Path(tmp_dir) / "scene.html"
            scene_path.write_text("<html></html>", encoding="utf-8")
            scene_uri = scene_path.resolve().as_uri()

            self.assertTrue(_is_allowed_scene_url(scene_uri, scene_uri))
            self.assertTrue(_is_allowed_scene_url("data:image/png;base64,iVBORw0KGgo=", scene_uri))
            self.assertTrue(_is_allowed_scene_url("data:image/svg+xml;utf8,<svg/>", scene_uri))
            self.assertTrue(_is_allowed_scene_url("about:blank", scene_uri))

    def test_blocks_disallowed_schemes_queries_fragments_and_traversal(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            scene_path = Path(tmp_dir) / "scene.html"
            other_path = Path(tmp_dir) / "other.txt"
            scene_path.write_text("<html></html>", encoding="utf-8")
            other_path.write_text("nope", encoding="utf-8")
            scene_uri = scene_path.resolve().as_uri()
            other_uri = other_path.resolve().as_uri()

            blocked_urls = [
                other_uri,
                "file:///etc/passwd",
                f"{scene_uri}?x=1",
                f"{scene_uri}?",
                f"{scene_uri}#frag",
                f"{scene_uri}#",
                f"{scene_uri}/",
                f"file://{Path(tmp_dir).resolve().as_posix()}/sub/../scene.html",
                f"file://{Path(tmp_dir).resolve().as_posix()}/sub/%2e%2e/scene.html",
                f"file://localhost{scene_path.resolve().as_posix()}",
                f"file://evil.example{scene_path.resolve().as_posix()}",
                "http://example.com/script.js",
                "https://example.com/image.png",
                "ws://localhost:9222/devtools",
                "wss://example.com/socket",
                "ftp://example.com/file",
                "filesystem:file:///temporary/a.txt",
                "about:srcdoc",
                "",
            ]
            for url in blocked_urls:
                with self.subTest(url=url):
                    self.assertFalse(_is_allowed_scene_url(url, scene_uri))


class TestRealChromiumSandboxBlocking(unittest.TestCase):
    def test_shared_helper_blocks_iframe_and_fetch_local_file_read(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            secret_file = Path(tmp_dir) / "secret.txt"
            secret_file.write_text(SECRET_CANARY, encoding="utf-8")
            secret_uri = secret_file.resolve().as_uri()

            scene_path = Path(tmp_dir) / "scene.html"
            scene_path.write_text(_build_exfil_scene_html(secret_uri), encoding="utf-8")

            failed_urls: List[str] = []
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True, env=_minimal_chromium_env())
                try:
                    context, page = _create_sandboxed_context_and_page(
                        browser,
                        scene_path,
                        viewport={"width": 1080, "height": 1920},
                    )
                    try:
                        page.on("requestfailed", lambda req: failed_urls.append(req.url))
                        page.goto(scene_path.resolve().as_uri(), wait_until="load", timeout=15000)
                        probe = page.evaluate("() => window.__probeDone")
                    finally:
                        context.close()
                finally:
                    browser.close()

            self.assertIn(secret_uri, failed_urls, f"Expected {secret_uri} to be aborted; failed_urls={failed_urls}")
            self.assertNotIn(SECRET_CANARY, str(probe.get("fetchText") or ""))
            self.assertNotIn(SECRET_CANARY, str(probe.get("iframeText") or ""))
            self.assertIsNotNone(probe.get("fetchError"))

    def test_check_scene_layout_and_render_html_to_mp4_block_secret_file(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            secret_file = Path(tmp_dir) / "secret.txt"
            secret_file.write_text(SECRET_CANARY, encoding="utf-8")
            secret_uri = secret_file.resolve().as_uri()

            scene_html = _build_exfil_scene_html(secret_uri)
            scene_path = Path(tmp_dir) / "scene_render.html"
            scene_path.write_text(scene_html, encoding="utf-8")
            out_mp4 = Path(tmp_dir) / "out.mp4"

            orig_factory = ai_code_module._create_sandboxed_context_and_page

            # 1) check_scene_layout
            layout_failed_urls: List[str] = []
            layout_probes: List[dict] = []

            def spy_factory_layout(browser, path, **kwargs):
                ctx, page = orig_factory(browser, path, **kwargs)
                page.on("requestfailed", lambda req: layout_failed_urls.append(req.url))
                orig_eval = page.evaluate

                def capture_eval(expr, *args, **kw):
                    if isinstance(expr, str) and "window.renderFrame" in expr and not layout_probes:
                        layout_probes.append(orig_eval("() => window.__probeDone"))
                    return orig_eval(expr, *args, **kw)

                page.evaluate = capture_eval
                return ctx, page

            with mock.patch.object(ai_code_module, "_create_sandboxed_context_and_page", side_effect=spy_factory_layout):
                check_scene_layout(scene_html, duration_s=1.0, width=1080, height=1920)

            self.assertIn(secret_uri, layout_failed_urls)
            self.assertTrue(layout_probes)
            self.assertNotIn(SECRET_CANARY, str(layout_probes[0].get("fetchText") or ""))
            self.assertNotIn(SECRET_CANARY, str(layout_probes[0].get("iframeText") or ""))

            # 2) _render_html_to_mp4
            render_failed_urls: List[str] = []
            render_probes: List[dict] = []

            def spy_factory_render(browser, path, **kwargs):
                ctx, page = orig_factory(browser, path, **kwargs)
                page.on("requestfailed", lambda req: render_failed_urls.append(req.url))
                orig_eval = page.evaluate

                def capture_eval(expr, *args, **kw):
                    if isinstance(expr, str) and "window.renderFrame" in expr and not render_probes:
                        render_probes.append(orig_eval("() => window.__probeDone"))
                    return orig_eval(expr, *args, **kw)

                page.evaluate = capture_eval
                return ctx, page

            provider = AICodeProvider()
            with mock.patch.object(ai_code_module, "_create_sandboxed_context_and_page", side_effect=spy_factory_render):
                try:
                    provider._render_html_to_mp4(
                        html_path=scene_path,
                        out_path=out_mp4,
                        duration_s=0.5,
                        fps=2,
                        width=1080,
                        height=1920,
                    )
                except RuntimeError as exc:
                    # Chromium rejects fetch('file://...') directly as a console error
                    self.assertIn("file", str(exc).lower())
                    self.assertNotIn(SECRET_CANARY, str(exc))
                else:
                    self.assertTrue(render_probes)
                    self.assertNotIn(SECRET_CANARY, str(render_probes[0].get("fetchText") or ""))
                    self.assertNotIn(SECRET_CANARY, str(render_probes[0].get("iframeText") or ""))
                    self.assertTrue(out_mp4.exists())

            self.assertIn(secret_uri, render_failed_urls)

            # 3) Iframe-only secret file load in _render_html_to_mp4 must render cleanly AND block the iframe
            iframe_only_html = f"""<!DOCTYPE html>
<html>
<head><meta charset="utf-8"><style>
  html, body {{ margin:0; padding:0; width:1080px; height:1920px; background:#101420; overflow:hidden; }}
  #box {{ position:absolute; left:200px; top:400px; width:300px; height:300px; background:#4f8cff; }}
</style></head>
<body>
  <div id="box" data-role="subject"></div>
  <iframe id="leak" src="{secret_uri}" style="width:10px;height:10px;border:0;"></iframe>
  <script>
    window.__iframeText = "";
    window.renderFrame = function(t) {{
      document.getElementById("box").style.transform = "translateX(" + (t * 80) + "px)";
      try {{
        const f = document.getElementById("leak");
        const doc = f.contentDocument || (f.contentWindow && f.contentWindow.document);
        window.__iframeText = doc && doc.body ? (doc.body.innerText || doc.body.textContent || "") : "";
      }} catch (e) {{
        window.__iframeText = "BLOCKED:" + String(e);
      }}
    }};
    window.renderFrame(0);
  </script>
</body>
</html>"""
            iframe_scene_path = Path(tmp_dir) / "scene_iframe.html"
            iframe_scene_path.write_text(iframe_only_html, encoding="utf-8")
            iframe_mp4 = Path(tmp_dir) / "iframe_out.mp4"
            iframe_failed_urls: List[str] = []
            iframe_texts: List[str] = []

            def spy_factory_iframe(browser, path, **kwargs):
                ctx, page = orig_factory(browser, path, **kwargs)
                page.on("requestfailed", lambda req: iframe_failed_urls.append(req.url))
                orig_eval = page.evaluate

                def capture_eval(expr, *args, **kw):
                    if isinstance(expr, str) and "window.renderFrame" in expr:
                        iframe_texts.append(str(orig_eval("() => window.__iframeText")))
                    return orig_eval(expr, *args, **kw)

                page.evaluate = capture_eval
                return ctx, page

            with mock.patch.object(ai_code_module, "_create_sandboxed_context_and_page", side_effect=spy_factory_iframe):
                provider._render_html_to_mp4(
                    html_path=iframe_scene_path,
                    out_path=iframe_mp4,
                    duration_s=0.5,
                    fps=2,
                    width=1080,
                    height=1920,
                )

            self.assertIn(secret_uri, iframe_failed_urls)
            self.assertTrue(iframe_mp4.exists())
            for txt in iframe_texts:
                self.assertNotIn(SECRET_CANARY, txt)


class TestSupabaseConditionalPatches(unittest.TestCase):
    def _make_storage(self, response_json):
        mock_session = mock.MagicMock()
        mock_resp = mock.MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = response_json
        mock_session.request.return_value = mock_resp
        storage = SupabaseRESTStorage("https://example.supabase.co", "sb_secret_test", session=mock_session)
        return storage, mock_session

    def test_patch_run_if_not_status_matches_and_returns_row(self):
        storage, session = self._make_storage([{"id": "run-1", "status": "RUNNING"}])
        result = storage.patch_run_if_not_status("run-1", ["CANCELLED", "COMPLETED"], {"status": "RUNNING"})
        self.assertIsNotNone(result)
        self.assertEqual(result["id"], "run-1")
        self.assertEqual(result["status"], "RUNNING")

        method, url = session.request.call_args[0]
        kwargs = session.request.call_args[1]
        self.assertEqual(method, "PATCH")
        self.assertTrue(url.endswith("/rest/v1/runs"))
        self.assertEqual(kwargs["params"], {"id": "eq.run-1", "status": "not.in.(CANCELLED,COMPLETED)"})
        self.assertEqual(kwargs["headers"]["Prefer"], "return=representation")

    def test_patch_run_if_not_status_returns_none_when_empty(self):
        storage, session = self._make_storage([])
        result = storage.patch_run_if_not_status("run-1", ["CANCELLED"], {"status": "RUNNING"})
        self.assertIsNone(result)
        kwargs = session.request.call_args[1]
        self.assertEqual(kwargs["params"]["status"], "not.in.(CANCELLED)")

    def test_update_job_if_not_status_matches_and_returns_row(self):
        storage, session = self._make_storage([{"id": "job-1", "status": "running"}])
        result = storage.update_job_if_not_status("job-1", ["cancelled", "done"], {"status": "running"})
        self.assertEqual(result, {"id": "job-1", "status": "running"})

        method, url = session.request.call_args[0]
        kwargs = session.request.call_args[1]
        self.assertEqual(method, "PATCH")
        self.assertTrue(url.endswith("/rest/v1/jobs"))
        self.assertEqual(kwargs["params"], {"id": "eq.job-1", "status": "not.in.(cancelled,done)"})
        self.assertEqual(kwargs["headers"]["Prefer"], "return=representation")

    def test_update_job_if_not_status_returns_none_when_empty(self):
        storage, session = self._make_storage([])
        result = storage.update_job_if_not_status("job-1", ["cancelled"], {"status": "running"})
        self.assertIsNone(result)
        kwargs = session.request.call_args[1]
        self.assertEqual(kwargs["params"]["status"], "not.in.(cancelled)")

    def test_empty_or_invalid_excluded_statuses_raises(self):
        storage, _ = self._make_storage([])
        with self.assertRaises(ValueError):
            storage.patch_run_if_not_status("run-1", [], {"status": "RUNNING"})
        with self.assertRaises(ValueError):
            storage.update_job_if_not_status("job-1", ["bad,status)"], {"status": "running"})


if __name__ == "__main__":
    unittest.main()
