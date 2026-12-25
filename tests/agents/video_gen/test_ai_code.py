"""Unit and integration tests for AICodeProvider engine."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

repo_root = str(Path(__file__).resolve().parents[3])
if repo_root not in sys.path:
    sys.path.insert(0, repo_root)

import core.llm.gateway as gateway
from core.testing import FakeLLM
from agents.video_gen.providers import ai_code as ai_code_module
from agents.video_gen.providers.ai_code import (
    AICodeProvider,
    check_scene_layout,
    has_requested_character,
    validate_character_svg,
)
from agents.video_gen.providers.base import CharacterModel


VALID_DESIGN_KIT = {
    "palette": {
        "primary": "#3b82f6",
        "secondary": "#1d4ed8",
        "accent": "#f59e0b",
        "background": "#0f172a",
        "text": "#f8fafc",
    },
    "fonts": {
        "heading": "system-ui, -apple-system, sans-serif",
        "body": "system-ui, -apple-system, sans-serif",
    },
    "character_svg": "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 100 100'><circle cx='50' cy='50' r='40' fill='#3b82f6'/></svg>",
}

VALID_HTML = """<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8">
  <style>
    body {
      margin: 0;
      padding: 0;
      width: 1080px;
      height: 1920px;
      background: #0f172a;
      color: #f8fafc;
      overflow: hidden;
      position: relative;
      font-family: system-ui, sans-serif;
    }
    #box {
      position: absolute;
      left: 362px;
      top: 525px;
      width: 300px;
      height: 300px;
      background: #3b82f6;
      border-radius: 20px;
    }
  </style>
</head>
<body>
  <div data-role="background" style="position:absolute;inset:0;background:#0f172a;"></div>
  <div id="box" data-role="subject"></div>
  <script>
    window.renderFrame = function(t) {
      var box = document.getElementById('box');
      if (box) {
        var dx = Math.sin(t * 3.1) * 90;
        var dy = Math.cos(t * 2.3) * 40;
        box.style.transform = 'translate(' + dx + 'px, ' + dy + 'px) rotate(' + (t * 110) + 'deg)';
      }
    };
  </script>
</body>
</html>"""


class TestAICodeProvider(unittest.TestCase):
    def setUp(self):
        FakeLLM.reset()
        self.fake = FakeLLM.get_instance()
        self._orig_config = gateway._AGENTS_CONFIG_CACHE
        gateway._AGENTS_CONFIG_CACHE = {
            "defaults": {"provider": "fake", "model": "fake-model"},
            "agents": {
                "video_gen": {
                    "provider": "fake",
                    "model": "fake-model",
                    "backup": {"provider": "fake", "model": "fake-backup-model"},
                }
            },
        }
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.run_dir = Path(self.tmp_dir.name)
        self.agent_dir = self.run_dir / "video_gen"
        self.agent_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        self.tmp_dir.cleanup()
        gateway._AGENTS_CONFIG_CACHE = self._orig_config
        FakeLLM.reset()

    def test_calls_llm_complete_without_hardcoded_model(self):
        """AICodeProvider calls core.llm.complete(agent='video_gen', ...) with no model= kwarg."""
        captured_calls = []

        class _Resp:
            def __init__(self, data):
                self.data = data
                self.text = json.dumps(data)

        def fake_complete(*args, **kwargs):
            captured_calls.append((args, kwargs))
            if len(captured_calls) == 1:
                return _Resp(VALID_DESIGN_KIT)
            return _Resp({"html": VALID_HTML})

        with mock.patch.object(ai_code_module, "complete", side_effect=fake_complete), \
             mock.patch.object(ai_code_module, "check_scene_layout", return_value=[]), \
             mock.patch.object(AICodeProvider, "_render_html_to_mp4") as mock_render, \
             mock.patch.object(ai_code_module, "probe_video", return_value=(2.0, 1080, 1920)):
            provider = AICodeProvider()
            self.assertEqual(provider.name, "ai_code")
            character = CharacterModel.build(description="Robot")
            provider.prepare(run_ctx={"run_dir": str(self.run_dir), "agent_dir": self.agent_dir}, character=character)

            out_mp4 = self.agent_dir / "clips" / "scene_1.mp4"
            clip = provider.generate(
                scene={"id": 1, "visual_prompt": "Spinning cube", "duration_hint_s": 2.0},
                character=character,
                out_path=out_mp4,
            )
            mock_render.assert_called_once()

        self.assertEqual(clip.provider, "ai_code")
        self.assertEqual(len(captured_calls), 2)
        for _args, kwargs in captured_calls:
            self.assertEqual(kwargs.get("agent"), "video_gen")
            self.assertNotIn("model", kwargs)

    def test_real_render_to_mp4_with_render_frame(self):
        """FakeLLM returns valid HTML with renderFrame -> real render to short 1080x1920 MP4."""
        self.fake.set_response("video_gen", VALID_DESIGN_KIT)

        provider = AICodeProvider()
        character = CharacterModel.build(description="Friendly tech robot")
        provider.prepare(run_ctx={"run_dir": str(self.run_dir), "agent_dir": self.agent_dir}, character=character)

        self.fake.set_response("video_gen", {"html": VALID_HTML})

        out_mp4 = self.agent_dir / "clips" / "scene_1.mp4"
        scene = {"id": 1, "visual_prompt": "Rotating robot interface", "duration_hint_s": 2.0}

        clip_info = provider.generate(
            scene=scene,
            character=character,
            out_path=out_mp4,
            target={"fps": 5, "duration_s": 2.0, "width": 1080, "height": 1920},
        )

        self.assertTrue(out_mp4.exists())
        self.assertEqual(clip_info.scene_id, 1)
        self.assertEqual(clip_info.provider, "ai_code")
        self.assertEqual(clip_info.width, 1080)
        self.assertEqual(clip_info.height, 1920)
        self.assertGreaterEqual(clip_info.duration_s, 1.9)

        scene_html_file = self.agent_dir / "scenes" / "1.html"
        self.assertTrue(scene_html_file.exists())

    def test_network_requests_blocked_in_sandbox(self):
        """Page requesting an external URL has requests aborted by Playwright route handler."""
        html_with_network = """<!DOCTYPE html>
<html>
<head>
  <style>body { margin: 0; width: 1080px; height: 1920px; background: #111; }</style>
</head>
<body>
  <img src="https://example.com/blocked_image.png" alt="Blocked External">
  <script>
    window.renderFrame = function(t) {};
  </script>
</body>
</html>"""
        self.fake.set_response("video_gen", VALID_DESIGN_KIT)
        provider = AICodeProvider()
        character = CharacterModel.build(description="Explorer")
        provider.prepare(run_ctx={"run_dir": str(self.run_dir), "agent_dir": self.agent_dir}, character=character)

        self.fake.set_response("video_gen", {"html": html_with_network})
        out_mp4 = self.agent_dir / "clips" / "scene_net.mp4"
        scene = {"id": 1, "visual_prompt": "Network test", "duration_hint_s": 2.0}

        with mock.patch.object(ai_code_module, "check_scene_layout", return_value=[]):
            clip_info = provider.generate(
                scene=scene,
                character=character,
                out_path=out_mp4,
                target={"fps": 5, "duration_s": 2.0, "width": 1080, "height": 1920},
            )
        self.assertTrue(out_mp4.exists())
        self.assertEqual(clip_info.width, 1080)

    def test_missing_render_frame_retries_once_with_error_then_fails(self):
        """If renderFrame is missing and retry also lacks renderFrame, scene fails."""
        invalid_html = "<html><body><h1>No renderFrame here</h1></body></html>"

        self.fake.set_response("video_gen", VALID_DESIGN_KIT)
        provider = AICodeProvider()
        character = CharacterModel.build(description="Artist")
        provider.prepare(run_ctx={"run_dir": str(self.run_dir), "agent_dir": self.agent_dir}, character=character)

        self.fake.set_response("video_gen", {"html": invalid_html})
        out_mp4 = self.agent_dir / "clips" / "scene_fail.mp4"
        scene = {"id": 42, "visual_prompt": "Broken animation", "duration_hint_s": 2.0}

        with self.assertRaises(RuntimeError) as ctx:
            provider.generate(
                scene=scene,
                character=character,
                out_path=out_mp4,
                target={"fps": 5, "duration_s": 2.0},
            )

        self.assertIn("Scene 42", str(ctx.exception))
        self.assertIn("window.renderFrame", str(ctx.exception))

        video_gen_calls = [c for c in self.fake.recorded_calls if c["agent"] == "video_gen"]
        self.assertEqual(len(video_gen_calls), 3)

    def test_missing_render_frame_recovers_on_retry(self):
        """If initial HTML lacks renderFrame but retry corrects it, generation succeeds."""
        self.fake.set_response("video_gen", VALID_DESIGN_KIT)
        provider = AICodeProvider()
        character = CharacterModel.build(description="Scientist")
        provider.prepare(run_ctx={"run_dir": str(self.run_dir), "agent_dir": self.agent_dir}, character=character)

        original_call = self.fake.call

        def dynamic_call(agent, model, messages, expect_json=False):
            if agent == "video_gen":
                has_assistant_msg = any(m.get("role") == "assistant" for m in messages)
                if has_assistant_msg:
                    return json.dumps({"html": VALID_HTML}), 10, 10
                return json.dumps({"html": "<html><body>Missing renderFrame</body></html>"}), 10, 10
            return original_call(agent, model, messages, expect_json=expect_json)

        self.fake.call = dynamic_call

        out_mp4 = self.agent_dir / "clips" / "scene_recover.mp4"
        scene = {"id": 7, "visual_prompt": "Recovery test", "duration_hint_s": 2.0}

        clip_info = provider.generate(
            scene=scene,
            character=character,
            out_path=out_mp4,
            target={"fps": 5, "duration_s": 2.0},
        )
        self.assertTrue(out_mp4.exists())
        self.assertEqual(clip_info.scene_id, 7)

    def test_design_kit_and_character_created_once_and_reused(self):
        """prepare() is executed once per run, writing kit files and reusing them."""
        self.fake.set_response("video_gen", VALID_DESIGN_KIT)
        provider = AICodeProvider()
        character = CharacterModel.build(description="Chef")
        run_ctx = {"run_dir": str(self.run_dir), "agent_dir": self.agent_dir}

        provider.prepare(run_ctx=run_ctx, character=character)

        kit_path = self.agent_dir / "design_kit.json"
        svg_path = self.agent_dir / "character.svg"
        self.assertTrue(kit_path.exists())
        self.assertTrue(svg_path.exists())

        call_count_before = len(self.fake.recorded_calls)
        provider2 = AICodeProvider()
        provider2.prepare(run_ctx=run_ctx, character=character)
        self.assertEqual(len(self.fake.recorded_calls), call_count_before)

    def test_character_slot_replaced_with_identical_content_across_two_scenes(self):
        """{{CHARACTER}} slot token is replaced with identical content across multiple scenes."""
        self.fake.set_response("video_gen", VALID_DESIGN_KIT)
        provider = AICodeProvider()
        character = CharacterModel.build(description="Friendly robot")
        run_ctx = {"run_dir": str(self.run_dir), "agent_dir": self.agent_dir}
        provider.prepare(run_ctx=run_ctx, character=character)

        html_slot_scene1 = VALID_HTML.replace('<div id="box" data-role="subject"></div>', '<div id="box" data-role="subject">{{CHARACTER}}</div>')
        html_slot_scene2 = VALID_HTML.replace('<div id="box" data-role="subject"></div>', '<div id="box" data-role="subject" class="scene2">{{CHARACTER}}</div>')

        self.fake.set_response("video_gen", {"html": html_slot_scene1})
        out1 = self.agent_dir / "clips" / "scene_1.mp4"
        provider.generate(
            scene={"id": 1, "visual_prompt": "Scene 1", "duration_hint_s": 2.0},
            character=character,
            out_path=out1,
            target={"fps": 5, "duration_s": 2.0},
        )

        self.fake.set_response("video_gen", {"html": html_slot_scene2})
        out2 = self.agent_dir / "clips" / "scene_2.mp4"
        provider.generate(
            scene={"id": 2, "visual_prompt": "Scene 2", "duration_hint_s": 2.0},
            character=character,
            out_path=out2,
            target={"fps": 5, "duration_s": 2.0},
        )

        scenes_dir = self.agent_dir / "scenes"
        html1_text = (scenes_dir / "1.html").read_text(encoding="utf-8")
        html2_text = (scenes_dir / "2.html").read_text(encoding="utf-8")

        self.assertNotIn("{{CHARACTER}}", html1_text)
        self.assertNotIn("{{CHARACTER}}", html2_text)
        self.assertIn(VALID_DESIGN_KIT["character_svg"], html1_text)
        self.assertIn(VALID_DESIGN_KIT["character_svg"], html2_text)

    def test_no_base64_or_svg_in_scene_prompt_messages(self):
        """Scene prompt messages contain character description and viewBox, but NO raw SVG or base64 bytes."""
        self.fake.set_response("video_gen", VALID_DESIGN_KIT)
        provider = AICodeProvider()
        character = CharacterModel.build(description="Teal Visor Robot")
        run_ctx = {"run_dir": str(self.run_dir), "agent_dir": self.agent_dir}
        provider.prepare(run_ctx=run_ctx, character=character)

        self.fake.set_response("video_gen", {"html": VALID_HTML})
        out1 = self.agent_dir / "clips" / "scene_inspect.mp4"
        provider.generate(
            scene={"id": 1, "visual_prompt": "Inspector prompt", "duration_hint_s": 2.0},
            character=character,
            out_path=out1,
            target={"fps": 5, "duration_s": 2.0},
        )

        scene_calls = [c for c in self.fake.recorded_calls if any("Scene ID:" in m.get("content", "") for m in c.get("messages", []))]
        self.assertTrue(len(scene_calls) >= 1)
        for call in scene_calls:
            for msg in call["messages"]:
                content = msg.get("content", "")
                self.assertNotIn("<svg", content)
                self.assertNotIn("data:image", content)
                self.assertNotIn("base64", content)
            user_msg = next(m["content"] for m in call["messages"] if m["role"] == "user")
            self.assertIn("Teal Visor Robot", user_msg)
            self.assertIn("{{CHARACTER}}", user_msg)

    def test_watchdog_fires_on_infinite_loop_render_frame(self):
        """Watchdog closes browser and terminates stuck renderFrame with clear 'render timed out' error."""
        self.fake.set_response("video_gen", VALID_DESIGN_KIT)
        provider = AICodeProvider(render_timeout_s=1.0)
        character = CharacterModel.build(description="Robot")
        run_ctx = {"run_dir": str(self.run_dir), "agent_dir": self.agent_dir}
        provider.prepare(run_ctx=run_ctx, character=character)

        infinite_loop_html = """<!DOCTYPE html>
<html>
<head>
  <script>
    window.renderFrame = function(t) {
      var start = Date.now();
      while (Date.now() - start < 30000) {}
    };
  </script>
</head>
<body>Infinite loop</body>
</html>"""

        self.fake.set_response("video_gen", {"html": infinite_loop_html})
        out_mp4 = self.agent_dir / "clips" / "scene_timeout.mp4"

        with self.assertRaises(RuntimeError) as ctx:
            provider.generate(
                scene={"id": "timeout_scene", "visual_prompt": "Hang", "duration_hint_s": 2.0},
                character=character,
                out_path=out_mp4,
                target={"fps": 5, "duration_s": 2.0},
            )
        self.assertIn("render timed out", str(ctx.exception).lower())

    def test_has_requested_character_helper(self):
        """has_requested_character is True only with non-empty description or reference_image/image_path."""
        self.assertFalse(has_requested_character(None))
        self.assertFalse(has_requested_character(CharacterModel.build(description="")))
        self.assertFalse(has_requested_character(CharacterModel.build(description="   ")))
        self.assertTrue(has_requested_character(CharacterModel.build(description="Friendly robot")))
        self.assertTrue(has_requested_character(CharacterModel.build(description="", reference_image="/tmp/x.png")))
        self.assertTrue(has_requested_character({"description": " ", "image_path": "/tmp/y.jpg"}))
        self.assertFalse(has_requested_character({"description": " ", "image_path": "  "}))

    def test_fix1_no_character_skips_svg_ignores_cache_and_strips_token(self):
        """No requested character -> no character.svg, cached svg ignored, no {{CHARACTER}} in prompt, token stripped."""
        # Pre-seed stale cached character.svg that MUST be ignored
        stale_svg = self.agent_dir / "character.svg"
        stale_svg.write_text("<svg viewBox='0 0 100 100'><text>STALE</text></svg>", encoding="utf-8")

        kit_no_char = {
            "palette": VALID_DESIGN_KIT["palette"],
            "fonts": VALID_DESIGN_KIT["fonts"],
            "background_style": "Warm paper texture",
            "line_weight": "2px ink outline",
            "lighting": "Soft diffused studio light",
        }
        self.fake.set_response("video_gen", kit_no_char)
        provider = AICodeProvider()
        character = CharacterModel.build(description="", reference_image=None)
        run_ctx = {"run_dir": str(self.run_dir), "agent_dir": self.agent_dir}
        provider.prepare(run_ctx=run_ctx, character=character)

        # Design kit prompt must NOT request character_svg or mention character
        prep_calls = [c for c in self.fake.recorded_calls if c["agent"] == "video_gen"]
        self.assertEqual(len(prep_calls), 1)
        prep_text = "\n".join(m.get("content", "") for m in prep_calls[0]["messages"])
        self.assertNotIn("character_svg", prep_text)
        self.assertNotIn("character", prep_text.lower())

        # Remove stale file check: provider MUST NOT have loaded it or generated a new one
        self.assertEqual(provider.character_svg, "")
        self.assertEqual(provider.character_slot_content, "")

        # Also verify fresh dir does NOT create character.svg
        fresh_agent_dir = self.run_dir / "fresh_video_gen"
        fresh_agent_dir.mkdir(parents=True, exist_ok=True)
        provider_fresh = AICodeProvider()
        provider_fresh.prepare(run_ctx={"run_dir": str(self.run_dir), "agent_dir": fresh_agent_dir}, character=character)
        self.assertFalse((fresh_agent_dir / "character.svg").exists())
        self.assertTrue((fresh_agent_dir / "design_kit.json").exists())

        # Scene HTML containing leftover {{CHARACTER}} must have it stripped and prompt must not mention it
        html_with_leftover = VALID_HTML.replace('<div id="box" data-role="subject"></div>', '<div id="box" data-role="subject">{{CHARACTER}}</div>')
        self.fake.set_response("video_gen", {"html": html_with_leftover})
        out_mp4 = self.agent_dir / "clips" / "scene_nochar.mp4"
        with mock.patch.object(ai_code_module, "check_scene_layout", return_value=[]), \
             mock.patch.object(AICodeProvider, "_render_html_to_mp4"), \
             mock.patch.object(ai_code_module, "probe_video", return_value=(2.0, 1080, 1920)):
            provider.generate(
                scene={"id": 1, "visual_prompt": "Abstract rising chart", "narration": "Growth accelerates"},
                character=character,
                out_path=out_mp4,
            )

        scene_html = (self.agent_dir / "scenes" / "1.html").read_text(encoding="utf-8")
        self.assertNotIn("{{CHARACTER}}", scene_html)
        self.assertNotIn("STALE", scene_html)

        scene_calls = [c for c in self.fake.recorded_calls if any("Scene ID:" in m.get("content", "") for m in c.get("messages", []))]
        self.assertEqual(len(scene_calls), 1)
        scene_prompt = "\n".join(m.get("content", "") for m in scene_calls[0]["messages"])
        self.assertNotIn("{{CHARACTER}}", scene_prompt)
        self.assertNotIn("character", scene_prompt.lower())

    def test_fix2_validate_character_svg_rules(self):
        """validate_character_svg rejects invalid/model-sheet SVGs and accepts clean single-figure SVG."""
        clean_svg = (
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 200 400">'
            '  <g id="character">'
            '    <g id="head"><circle cx="100" cy="60" r="30" fill="#ffd"/></g>'
            '    <g id="body"><path d="M80 95 L120 95 L125 260 L75 260 Z" fill="#3b82f6"/></g>'
            '    <g id="arms"><rect x="55" y="100" width="20" height="110" fill="#ffd"/></g>'
            '    <g id="legs"><rect x="82" y="260" width="14" height="120" fill="#1e293b"/></g>'
            '  </g>'
            '</svg>'
        )
        self.assertEqual(validate_character_svg(clean_svg), [])

        # Tall narrow single-character path (>=85% height only, <85% width) should PASS
        tall_path_svg = (
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 200 400">'
            '  <path d="M70 10 L130 10 L130 390 L70 390 Z" fill="#3b82f6"/>'
            '</svg>'
        )
        self.assertEqual(validate_character_svg(tall_path_svg), [])

        # Reject <text> and <tspan>
        self.assertTrue(validate_character_svg('<svg viewBox="0 0 100 100"><text>Hi</text></svg>'))
        self.assertTrue(validate_character_svg('<svg viewBox="0 0 100 100"><tspan>Hi</tspan></svg>'))

        # Reject full-viewBox <rect> (numeric >=85% and "100%")
        self.assertTrue(validate_character_svg('<svg viewBox="0 0 100 100"><rect x="0" y="0" width="90" height="90" fill="#fff"/></svg>'))
        self.assertTrue(validate_character_svg('<svg viewBox="0 0 100 100"><rect width="100%" height="100%" fill="#fff"/></svg>'))

        # Reject full-viewBox <path> (absolute and relative)
        self.assertTrue(validate_character_svg('<svg viewBox="0 0 100 100"><path d="M0 0 L95 0 L95 95 L0 95 Z" fill="#fff"/></svg>'))
        self.assertTrue(validate_character_svg('<svg viewBox="0 0 100 100"><path d="M5 5 h90 v90 h-90 z" fill="#fff"/></svg>'))

        # Reject model-sheet / poster keywords
        for bad_kw in ("model sheet", "swatch", "expression", "color palette", "spec-height", "turnaround", "grid", "panel"):
            errs = validate_character_svg(f'<svg viewBox="0 0 100 100"><!-- {bad_kw} --><circle cx="50" cy="50" r="10"/></svg>')
            self.assertTrue(errs, f"Expected keyword '{bad_kw}' to be rejected")

        self.assertTrue(validate_character_svg('<svg viewBox="0 0 100 100"><g id="swatch-1"><circle cx="50" cy="50" r="10"/></g></svg>'))
        self.assertTrue(validate_character_svg('<svg viewBox="0 0 100 100"><title>Character Model Sheet</title><circle cx="50" cy="50" r="10"/></svg>'))

        # Reject multiple top-level figure/pose/view/panel/head groups
        multi_top_svg = (
            '<svg viewBox="0 0 400 400">'
            '  <g id="pose-1"><circle cx="50" cy="50" r="20"/><rect x="40" y="70" width="20" height="40"/></g>'
            '  <g id="pose-2"><circle cx="200" cy="50" r="20"/><rect x="190" y="70" width="20" height="40"/></g>'
            '</svg>'
        )
        self.assertTrue(validate_character_svg(multi_top_svg))

        # Reject multiple head/expression groups inside a single wrapper group
        multi_inner_svg = (
            '<svg viewBox="0 0 400 400">'
            '  <g id="character">'
            '    <g id="head-1"><circle cx="50" cy="50" r="20"/></g>'
            '    <g id="head-2"><circle cx="150" cy="50" r="20"/></g>'
            '  </g>'
            '</svg>'
        )
        self.assertTrue(validate_character_svg(multi_inner_svg))

        # Reject invalid XML and non-svg root
        self.assertTrue(validate_character_svg("<svg><broken>"))
        self.assertTrue(validate_character_svg("<div>not svg</div>"))

    def test_fix2_prepare_retries_once_on_invalid_svg_then_succeeds(self):
        """prepare() retries once feeding validation errors back when character.svg fails validation."""
        bad_svg = '<svg viewBox="0 0 100 100"><rect width="100%" height="100%" fill="#000"/><text>Sheet</text></svg>'
        good_svg = '<svg viewBox="0 0 100 200"><g id="character"><circle cx="50" cy="40" r="20"/><rect x="35" y="65" width="30" height="90"/></g></svg>'

        calls = []

        class _Resp:
            def __init__(self, data):
                self.data = data
                self.text = json.dumps(data)

        def fake_complete(*args, **kwargs):
            calls.append(kwargs)
            svg = bad_svg if len(calls) == 1 else good_svg
            return _Resp({**VALID_DESIGN_KIT, "character_svg": svg})

        with mock.patch.object(ai_code_module, "complete", side_effect=fake_complete):
            provider = AICodeProvider()
            provider.prepare(
                run_ctx={"run_dir": str(self.run_dir), "agent_dir": self.agent_dir},
                character=CharacterModel.build(description="Hero"),
            )

        self.assertEqual(len(calls), 2)
        retry_user_msg = calls[1]["messages"][-1]["content"]
        self.assertIn("<text>", retry_user_msg)
        self.assertIn("100%", retry_user_msg)
        self.assertEqual((self.agent_dir / "character.svg").read_text(encoding="utf-8"), good_svg)

    def test_fix2_prepare_raises_after_second_invalid_svg(self):
        """prepare() raises RuntimeError with validation errors if retry SVG is still invalid."""
        bad_svg = '<svg viewBox="0 0 100 100"><text>Still bad</text></svg>'
        self.fake.set_response("video_gen", {**VALID_DESIGN_KIT, "character_svg": bad_svg})

        provider = AICodeProvider()
        with self.assertRaises(RuntimeError) as ctx:
            provider.prepare(
                run_ctx={"run_dir": str(self.run_dir), "agent_dir": self.agent_dir},
                character=CharacterModel.build(description="Hero"),
            )

        self.assertIn("validation", str(ctx.exception).lower())
        self.assertIn("<text>", str(ctx.exception))
        self.assertFalse((self.agent_dir / "character.svg").exists())

    def test_fix3_scene_prompt_art_direction_and_design_kit_cohesion(self):
        """Scene prompt includes safe zones, text limits, 0.5s entrance, and design kit cohesion fields."""
        custom_kit = {
            **VALID_DESIGN_KIT,
            "background_style": "Matte charcoal blueprint grid",
            "line_weight": "4px bold monoline",
            "lighting": "Dramatic neon rim light",
        }
        self.fake.set_response("video_gen", custom_kit)
        provider = AICodeProvider()
        character = CharacterModel.build(description="Engineer")
        provider.prepare(run_ctx={"run_dir": str(self.run_dir), "agent_dir": self.agent_dir}, character=character)

        saved_kit = json.loads((self.agent_dir / "design_kit.json").read_text(encoding="utf-8"))
        self.assertEqual(saved_kit["background_style"], "Matte charcoal blueprint grid")
        self.assertEqual(saved_kit["line_weight"], "4px bold monoline")
        self.assertEqual(saved_kit["lighting"], "Dramatic neon rim light")

        self.fake.set_response("video_gen", {"html": VALID_HTML})
        with mock.patch.object(ai_code_module, "check_scene_layout", return_value=[]), \
             mock.patch.object(AICodeProvider, "_render_html_to_mp4"), \
             mock.patch.object(ai_code_module, "probe_video", return_value=(3.0, 1080, 1920)):
            provider.generate(
                scene={"id": 1, "visual_prompt": "Gear turning", "narration": "Momentum builds"},
                character=character,
                out_path=self.agent_dir / "clips" / "scene_art.mp4",
            )

        scene_calls = [c for c in self.fake.recorded_calls if any("Scene ID:" in m.get("content", "") for m in c.get("messages", []))]
        full_prompt = "\n".join(m.get("content", "") for m in scene_calls[0]["messages"])
        for expected in (
            "y=270",
            "y=1080",
            "y=1250",
            "65 px",
            "120 px",
            "4 words",
            "64 px",
            "0.5 s",
            'data-role="subject"',
            'data-role="background"',
            "20%",
            "1.0 s",
            "Matte charcoal blueprint grid",
            "4px bold monoline",
            "Dramatic neon rim light",
        ):
            self.assertIn(expected, full_prompt)

    def test_fix7_jpeg95_mjpeg_pipe_and_scene_timings(self):
        """_render_html_to_mp4 captures JPEG quality=95 and pipes -vcodec mjpeg to FFmpeg; timings recorded."""
        html_file = self.agent_dir / "scenes" / "jpeg_test.html"
        html_file.parent.mkdir(parents=True, exist_ok=True)
        html_file.write_text(VALID_HTML, encoding="utf-8")
        out_mp4 = self.agent_dir / "clips" / "jpeg_test.mp4"

        mock_page = mock.MagicMock()
        mock_page.evaluate.side_effect = [True, None, None]
        mock_page.screenshot.return_value = b"\xff\xd8\xff\xe0fakejpeg"

        mock_context = mock.MagicMock()
        mock_context.new_page.return_value = mock_page
        mock_browser = mock.MagicMock()
        mock_browser.new_context.return_value = mock_context

        mock_pw = mock.MagicMock()
        mock_pw.chromium.launch.return_value = mock_browser

        mock_pw_cm = mock.MagicMock()
        mock_pw_cm.__enter__.return_value = mock_pw
        mock_pw_cm.__exit__.return_value = False

        mock_proc = mock.MagicMock()
        mock_proc.returncode = 0
        mock_proc.poll.return_value = 0

        provider = AICodeProvider()
        with mock.patch.object(ai_code_module, "sync_playwright", return_value=mock_pw_cm), \
             mock.patch.object(ai_code_module.subprocess, "Popen", return_value=mock_proc) as mock_popen:
            provider._render_html_to_mp4(
                html_path=html_file,
                out_path=out_mp4,
                duration_s=1.0,
                fps=2,
                width=1080,
                height=1920,
            )

        mock_page.screenshot.assert_called_with(type="jpeg", quality=95)
        self.assertEqual(mock_page.screenshot.call_count, 2)
        ffmpeg_cmd = mock_popen.call_args[0][0]
        vcodec_idx = ffmpeg_cmd.index("-vcodec")
        self.assertEqual(ffmpeg_cmd[vcodec_idx + 1], "mjpeg")

        # Verify timings dictionary populated by _generate_html_with_retry
        self.fake.set_response("video_gen", VALID_DESIGN_KIT)
        character = CharacterModel.build(description="Timer bot")
        provider.prepare(run_ctx={"run_dir": str(self.run_dir), "agent_dir": self.agent_dir}, character=character)
        self.fake.set_response("video_gen", {"html": VALID_HTML})
        with mock.patch.object(ai_code_module, "check_scene_layout", return_value=[]), \
             mock.patch.object(AICodeProvider, "_render_html_to_mp4"), \
             mock.patch.object(ai_code_module, "probe_video", return_value=(2.0, 1080, 1920)):
            provider.generate(
                scene={"id": "timed_1", "visual_prompt": "Clock", "narration": "Tick tock"},
                character=character,
                out_path=self.agent_dir / "clips" / "timed_1.mp4",
            )
        self.assertIn("timed_1", provider.last_scene_timings)
        timing = provider.last_scene_timings["timed_1"]
        self.assertIn("llm_time_s", timing)
        self.assertIn("render_time_s", timing)
        self.assertGreaterEqual(timing["llm_time_s"], 0.0)
        self.assertGreaterEqual(timing["render_time_s"], 0.0)
        self.assertEqual(provider.last_scene_models.get("timed_1"), "fake-model")

    def test_layout_repair_loop_feeds_violations_and_keeps_fewest(self):
        """Repair loop feeds exact violations back, runs up to 2 repairs, keeps best attempt, records model & layout."""
        html_a0 = VALID_HTML.replace("</body>", "<!-- v0 --></body>")
        html_a1 = VALID_HTML.replace("</body>", "<!-- v1 --></body>")
        html_a2 = VALID_HTML.replace("</body>", "<!-- v2 --></body>")

        class _Resp:
            def __init__(self, data, model):
                self.data = data
                self.text = json.dumps(data)
                self.model = model

        llm_calls = []
        responses = [
            _Resp(VALID_DESIGN_KIT, "kit-model"),
            _Resp({"html": html_a0}, "model-attempt-0"),
            _Resp({"html": html_a1}, "model-attempt-1"),
            _Resp({"html": html_a2}, "model-attempt-2"),
        ]

        def fake_complete(*args, **kwargs):
            llm_calls.append(kwargs)
            return responses[len(llm_calls) - 1]

        layout_results = [
            ["v0-err1: font < 64px", "v0-err2: > 4 words", "v0-err3: subtitle zone"],  # attempt 0 -> 3 violations
            ["v1-err1: slight overflow"],                                                # attempt 1 -> 1 violation (BEST)
            ["v2-err1: missing subject", "v2-err2: static stretch"],                     # attempt 2 -> 2 violations
        ]

        with mock.patch.object(ai_code_module, "complete", side_effect=fake_complete), \
             mock.patch.object(ai_code_module, "check_scene_layout", side_effect=layout_results) as mock_check, \
             mock.patch.object(AICodeProvider, "_render_html_to_mp4") as mock_render, \
             mock.patch.object(ai_code_module, "probe_video", return_value=(4.0, 1080, 1920)):
            provider = AICodeProvider()
            character = CharacterModel.build(description="Robot")
            provider.prepare(run_ctx={"run_dir": str(self.run_dir), "agent_dir": self.agent_dir}, character=character)
            provider.generate(
                scene={"id": "rep_1", "visual_prompt": "Test repair", "duration_hint_s": 4.0},
                character=character,
                out_path=self.agent_dir / "clips" / "rep_1.mp4",
            )

        # 1 prepare + 1 initial scene + 2 repairs = 4 total LLM calls
        self.assertEqual(len(llm_calls), 4)
        self.assertEqual(mock_check.call_count, 3)
        mock_render.assert_called_once()

        # Repair 1 received exact attempt 0 violations
        rep1_msg = llm_calls[2]["messages"][-1]["content"]
        self.assertIn("v0-err1: font < 64px", rep1_msg)
        self.assertIn("v0-err2: > 4 words", rep1_msg)
        self.assertIn("v0-err3: subtitle zone", rep1_msg)

        # Repair 2 received exact attempt 1 violations
        rep2_msg = llm_calls[3]["messages"][-1]["content"]
        self.assertIn("v1-err1: slight overflow", rep2_msg)

        # Attempt 1 (fewest violations = 1) must be kept and written to disk
        saved_html = (self.agent_dir / "scenes" / "rep_1.html").read_text(encoding="utf-8")
        self.assertIn("<!-- v1 -->", saved_html)
        self.assertEqual(provider.last_scene_models["rep_1"], "model-attempt-1")

        layout = provider.last_scene_layout["rep_1"]
        self.assertEqual(len(layout["violations_before"]), 3)
        self.assertEqual(layout["violations_after"], ["v1-err1: slight overflow"])
        self.assertEqual(layout["repair_attempts"], 2)
        self.assertEqual(layout["attempt_counts"], [3, 1, 2])
        self.assertEqual(layout["kept_attempt"], 1)

    def test_layout_repair_loop_stops_early_when_fixed(self):
        """If repair attempt 1 yields 0 violations, repair loop stops early without calling attempt 2."""
        class _Resp:
            def __init__(self, data, model):
                self.data = data
                self.text = json.dumps(data)
                self.model = model

        responses = [
            _Resp(VALID_DESIGN_KIT, "kit-model"),
            _Resp({"html": VALID_HTML.replace("</body>", "<!-- bad --></body>")}, "model-bad"),
            _Resp({"html": VALID_HTML.replace("</body>", "<!-- fixed --></body>")}, "model-fixed"),
        ]
        call_idx = {"n": 0}

        def fake_complete(*args, **kwargs):
            r = responses[call_idx["n"]]
            call_idx["n"] += 1
            return r

        with mock.patch.object(ai_code_module, "complete", side_effect=fake_complete), \
             mock.patch.object(ai_code_module, "check_scene_layout", side_effect=[["v0: too small"], []]), \
             mock.patch.object(AICodeProvider, "_render_html_to_mp4"), \
             mock.patch.object(ai_code_module, "probe_video", return_value=(3.0, 1080, 1920)):
            provider = AICodeProvider()
            character = CharacterModel.build(description="Robot")
            provider.prepare(run_ctx={"run_dir": str(self.run_dir), "agent_dir": self.agent_dir}, character=character)
            provider.generate(
                scene={"id": "rep_early", "visual_prompt": "Early stop", "duration_hint_s": 3.0},
                character=character,
                out_path=self.agent_dir / "clips" / "rep_early.mp4",
            )

        self.assertEqual(call_idx["n"], 3)
        self.assertEqual(provider.last_scene_models["rep_early"], "model-fixed")
        layout = provider.last_scene_layout["rep_early"]
        self.assertEqual(layout["violations_before"], ["v0: too small"])
        self.assertEqual(layout["violations_after"], [])
        self.assertEqual(layout["repair_attempts"], 1)
        self.assertEqual(layout["attempt_counts"], [1, 0])
        self.assertEqual(layout["kept_attempt"], 1)


class TestCheckSceneLayoutRealChromium(unittest.TestCase):
    """Real Playwright Chromium tests verifying check_scene_layout catches every violation type."""

    @staticmethod
    def _scene(body_html: str, js_body: str = "", extra_style: str = "") -> str:
        return f"""<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8">
  <style>
    html, body {{
      margin: 0;
      padding: 0;
      width: 1080px;
      height: 1920px;
      background: #0f172a;
      color: #f8fafc;
      overflow: hidden;
      position: relative;
      font-family: Arial, sans-serif;
    }}
    {extra_style}
  </style>
</head>
<body>
  <div data-role="background" style="position:absolute;inset:0;background:linear-gradient(#0f172a,#1e293b);"></div>
  {body_html}
  <script>
    window.renderFrame = function(t) {{
      {js_body}
    }};
  </script>
</body>
</html>"""

    def test_compliant_animated_scene_passes(self):
        html = self._scene(
            body_html=(
                '<div id="subj" data-role="subject" style="position:absolute;left:220px;top:400px;width:500px;height:400px;">'
                '  <div id="orb" style="width:180px;height:180px;border-radius:50%;background:#3b82f6;margin:0 auto;"></div>'
                '  <div style="margin-top:40px;font-size:72px;font-weight:bold;text-align:center;">Fast AI</div>'
                '</div>'
                '<div data-role="background" style="position:absolute;left:0;top:1100px;width:1080px;height:140px;background:#1e293b;opacity:0.4;"></div>'
            ),
            js_body=(
                "var o = document.getElementById('orb');"
                "o.style.transform = 'translate(' + (Math.sin(t * 3.0) * 140) + 'px,' + (Math.cos(t * 2.5) * 35) + 'px) rotate(' + (t * 90) + 'deg)';"
            ),
        )
        violations = check_scene_layout(html, duration_s=3.0)
        self.assertEqual(violations, [], msg=f"Expected clean pass, got: {violations}")

    def test_catches_small_font_and_scaled_font_under_64px(self):
        html_small = self._scene(
            body_html=(
                '<div id="subj" data-role="subject" style="position:absolute;left:150px;top:400px;width:650px;height:400px;">'
                '  <div id="mover" style="width:200px;height:200px;background:#3b82f6;"></div>'
                '  <div style="font-size:48px;">Too Small</div>'
                '</div>'
            ),
            js_body="document.getElementById('mover').style.transform = 'translateX(' + (Math.sin(t * 3) * 150) + 'px)';",
        )
        v_small = check_scene_layout(html_small, duration_s=2.0)
        self.assertTrue(any("font-size" in v and "64px" in v for v in v_small), msg=v_small)

        # Scaled-down 100px font -> effective 50px < 64px
        html_scaled = self._scene(
            body_html=(
                '<div id="subj" data-role="subject" style="position:absolute;left:150px;top:400px;width:650px;height:400px;">'
                '  <div id="mover" style="width:200px;height:200px;background:#3b82f6;"></div>'
                '  <div style="font-size:100px;transform:scale(0.5);transform-origin:top left;">Scaled Text</div>'
                '</div>'
            ),
            js_body="document.getElementById('mover').style.transform = 'translateX(' + (Math.sin(t * 3) * 150) + 'px)';",
        )
        v_scaled = check_scene_layout(html_scaled, duration_s=2.0)
        self.assertTrue(any("50.0px" in v and "64px" in v for v in v_scaled), msg=v_scaled)

        # SVG <text> under effective 64px
        html_svg = self._scene(
            body_html=(
                '<svg data-role="subject" viewBox="0 0 1080 1920" width="1080" height="1920" style="position:absolute;left:0;top:0;">'
                '  <g data-role="subject">'
                '    <rect id="mover" x="300" y="450" width="220" height="220" fill="#3b82f6"/>'
                '    <text x="200" y="800" font-size="40" fill="#ffffff">Tiny SVG</text>'
                '  </g>'
                '</svg>'
            ),
            js_body="document.getElementById('mover').setAttribute('x', 200 + Math.sin(t * 3) * 180);",
        )
        v_svg = check_scene_layout(html_svg, duration_s=2.0)
        self.assertTrue(any("font-size" in v and "64px" in v for v in v_svg), msg=v_svg)

    def test_catches_too_many_words(self):
        html = self._scene(
            body_html=(
                '<div id="subj" data-role="subject" style="position:absolute;left:120px;top:380px;width:780px;height:500px;">'
                '  <div id="mover" style="width:160px;height:160px;background:#3b82f6;"></div>'
                '  <div style="font-size:70px;">One Two Three Four Five</div>'
                '</div>'
            ),
            js_body="document.getElementById('mover').style.transform = 'translateX(' + (Math.sin(t * 3) * 180) + 'px)';",
        )
        violations = check_scene_layout(html, duration_s=2.0)
        self.assertTrue(any("5 words" in v and "max 4" in v for v in violations), msg=violations)

    def test_catches_text_outside_safe_zone(self):
        html_left = self._scene(
            body_html=(
                '<div id="subj" data-role="subject" style="position:absolute;left:0;top:400px;width:800px;height:400px;">'
                '  <div id="mover" style="margin-left:250px;width:200px;height:200px;background:#3b82f6;"></div>'
                '  <div style="position:absolute;left:10px;top:250px;font-size:72px;">Left Edge</div>'
                '</div>'
            ),
            js_body="document.getElementById('mover').style.transform = 'translateX(' + (Math.sin(t * 3) * 150) + 'px)';",
        )
        v_left = check_scene_layout(html_left, duration_s=2.0)
        self.assertTrue(any("safe text zone" in v for v in v_left), msg=v_left)

        html_right = self._scene(
            body_html=(
                '<div id="subj" data-role="subject" style="position:absolute;left:100px;top:400px;width:980px;height:400px;">'
                '  <div id="mover" style="width:200px;height:200px;background:#3b82f6;"></div>'
                '  <div style="position:absolute;left:720px;top:250px;font-size:72px;white-space:nowrap;">Way Right</div>'
                '</div>'
            ),
            js_body="document.getElementById('mover').style.transform = 'translateX(' + (Math.sin(t * 3) * 150) + 'px)';",
        )
        v_right = check_scene_layout(html_right, duration_s=2.0)
        self.assertTrue(any("safe text zone" in v for v in v_right), msg=v_right)

    def test_catches_missing_and_out_of_bounds_subject(self):
        html_missing = self._scene(
            body_html='<div id="mover" style="position:absolute;left:300px;top:500px;width:250px;height:250px;background:#3b82f6;"></div>',
            js_body="document.getElementById('mover').style.transform = 'translateX(' + (Math.sin(t * 3) * 150) + 'px)';",
        )
        v_missing = check_scene_layout(html_missing, duration_s=2.0)
        self.assertTrue(any('missing visible [data-role="subject"]' in v for v in v_missing), msg=v_missing)

        html_oob = self._scene(
            body_html='<div id="mover" data-role="subject" style="position:absolute;left:300px;top:150px;width:250px;height:250px;background:#3b82f6;"></div>',
            js_body="document.getElementById('mover').style.transform = 'translateX(' + (Math.sin(t * 3) * 150) + 'px)';",
        )
        v_oob = check_scene_layout(html_oob, duration_s=2.0)
        self.assertTrue(any('[data-role="subject"]' in v and "y=270..1080" in v for v in v_oob), msg=v_oob)

    def test_catches_non_background_element_in_subtitle_zone(self):
        html = self._scene(
            body_html=(
                '<div id="subj" data-role="subject" style="position:absolute;left:300px;top:450px;width:300px;height:300px;background:#3b82f6;"></div>'
                '<div id="intruder" style="position:absolute;left:200px;top:1120px;width:400px;height:80px;background:#ef4444;"></div>'
            ),
            js_body="document.getElementById('subj').style.transform = 'translateX(' + (Math.sin(t * 3) * 150) + 'px)';",
        )
        violations = check_scene_layout(html, duration_s=2.0)
        self.assertTrue(any("subtitle zone" in v and "#intruder" in v for v in violations), msg=violations)

    def test_catches_squashed_element_under_20_percent(self):
        # CSS scaleX(0.05) squashing a 300x300 div (checked at t=1.5s inside 3.0s clip)
        html_css = self._scene(
            body_html=(
                '<div id="subj" data-role="subject" style="position:absolute;left:250px;top:450px;width:400px;height:350px;">'
                '  <div id="mover" style="width:300px;height:300px;background:#3b82f6;"></div>'
                '</div>'
            ),
            js_body=(
                "var m = document.getElementById('mover');"
                "m.style.transform = 'translateX(' + (Math.sin(t * 3) * 100) + 'px) scaleX(0.05)';"
            ),
        )
        v_css = check_scene_layout(html_css, duration_s=3.0)
        self.assertTrue(any("squashed" in v for v in v_css), msg=v_css)

        # SVG scale(0.05, 1) squashing a circle inside <g>
        html_svg = self._scene(
            body_html=(
                '<svg viewBox="0 0 1080 1920" width="1080" height="1920" style="position:absolute;left:0;top:0;">'
                '  <g id="globe" data-role="subject" transform="translate(500,650)">'
                '    <circle id="ring" cx="0" cy="0" r="140" fill="#3b82f6"/>'
                '  </g>'
                '</svg>'
            ),
            js_body=(
                "var g = document.getElementById('globe');"
                "g.setAttribute('transform', 'translate(' + (500 + Math.sin(t * 3) * 120) + ',650) scale(0.05, 1)');"
            ),
        )
        v_svg = check_scene_layout(html_svg, duration_s=3.0)
        self.assertTrue(any("squashed" in v for v in v_svg), msg=v_svg)

    def test_catches_static_stretch_over_1s(self):
        html = self._scene(
            body_html='<div id="subj" data-role="subject" style="position:absolute;left:300px;top:450px;width:300px;height:300px;background:#3b82f6;"></div>',
            js_body=(
                "var s = document.getElementById('subj');"
                "var x = t < 1.0 ? t * 200 : 200;"
                "s.style.transform = 'translateX(' + x + 'px)';"
            ),
        )
        violations = check_scene_layout(html, duration_s=3.0)
        self.assertTrue(any("static stretch" in v for v in violations), msg=violations)


class TestAICodeUserIdAndQuotaPropagation(unittest.TestCase):
    def test_user_id_forwarded_to_all_complete_calls_and_quota_error_reraised(self):
        """Prompt 4 Item 1 & 5: user_id forwarded to all 5 complete() calls; quota error re-raised immediately."""
        from core.llm.gateway import LLMResponse
        from core.llm.providers import LLMQuotaExhaustedError

        seen_user_ids = []
        call_step = {"n": 0}

        bad_svg = '<svg viewBox="0 0 200 200"><text x="10" y="20">NO</text></svg>'
        good_svg = '<svg viewBox="0 0 200 200"><circle cx="100" cy="100" r="40" fill="#38bdf8"/></svg>'
        kit_no_svg = {
            "palette": {"primary": "#38bdf8", "background": "#0f172a", "text": "#ffffff"},
            "fonts": {"heading": "sans-serif", "body": "sans-serif"},
        }
        valid_html = "<html><body><script>window.renderFrame=function(t){};</script></body></html>"

        def fake_complete(*args, **kwargs):
            seen_user_ids.append(kwargs.get("user_id"))
            call_step["n"] += 1
            n = call_step["n"]
            if n in (1, 2):
                return LLMResponse(
                    text=json.dumps(kit_no_svg),
                    data=kit_no_svg,
                    provider="fake",
                    model="fake-model",
                    tokens_in=1,
                    tokens_out=1,
                    cost_usd=0.0,
                    latency_ms=1,
                )
            if n == 3:
                d = {**kit_no_svg, "character_svg": bad_svg}
                return LLMResponse(
                    text=json.dumps(d),
                    data=d,
                    provider="fake",
                    model="fake-model",
                    tokens_in=1,
                    tokens_out=1,
                    cost_usd=0.0,
                    latency_ms=1,
                )
            if n == 4:
                d = {**kit_no_svg, "character_svg": good_svg}
                return LLMResponse(
                    text=json.dumps(d),
                    data=d,
                    provider="fake",
                    model="fake-model",
                    tokens_in=1,
                    tokens_out=1,
                    cost_usd=0.0,
                    latency_ms=1,
                )
            return LLMResponse(
                text=json.dumps({"html": valid_html}),
                data={"html": valid_html},
                provider="fake",
                model="fake-model",
                tokens_in=1,
                tokens_out=1,
                cost_usd=0.0,
                latency_ms=1,
            )

        with tempfile.TemporaryDirectory() as td:
            run_dir = Path(td)
            # Call 1: no-character design kit
            p1 = AICodeProvider()
            with mock.patch("agents.video_gen.providers.ai_code.complete", side_effect=fake_complete):
                p1.prepare({"run_dir": run_dir / "r1", "user_id": "user_42"}, CharacterModel.build(""))

            # Call 2: reference-image design kit
            ref_img = run_dir / "ref.png"
            ref_img.write_bytes(b"\x89PNG\r\n\x1a\n")
            p2 = AICodeProvider()
            with mock.patch("agents.video_gen.providers.ai_code.complete", side_effect=fake_complete):
                p2.prepare(
                    {"run_dir": run_dir / "r2", "user_id": "user_42"},
                    CharacterModel.build("robot", reference_image=str(ref_img)),
                )

            # Calls 3 & 4: character SVG kit + SVG validation retry
            p3 = AICodeProvider()
            with mock.patch("agents.video_gen.providers.ai_code.complete", side_effect=fake_complete):
                p3.prepare(
                    {"run_dir": run_dir / "r3", "user_id": "user_42"},
                    CharacterModel.build("friendly robot"),
                )

            # Call 5: scene HTML generation
            out_mp4 = run_dir / "r3" / "video_gen" / "clips" / "scene_1.mp4"
            out_mp4.parent.mkdir(parents=True, exist_ok=True)
            html_file = run_dir / "r3" / "video_gen" / "scenes" / "1.html"
            html_file.parent.mkdir(parents=True, exist_ok=True)
            with mock.patch("agents.video_gen.providers.ai_code.complete", side_effect=fake_complete), \
                 mock.patch("agents.video_gen.providers.ai_code.check_scene_layout", return_value=[]), \
                 mock.patch.object(p3, "_render_html_to_mp4", return_value=None):
                p3._generate_html_with_retry(
                    scene={"id": 1, "visual_prompt": "v", "narration": "n"},
                    character=CharacterModel.build("friendly robot"),
                    duration_s=3.0,
                    width=1080,
                    height=1920,
                    html_file=html_file,
                    out_path=out_mp4,
                    fps=30,
                    user_id="user_42",
                )

            self.assertEqual(seen_user_ids, ["user_42"] * 5)

            # Verify LLMQuotaExhaustedError propagates directly without retrying complete()
            quota_calls = []

            def quota_complete(*args, **kwargs):
                quota_calls.append(kwargs.get("user_id"))
                raise LLMQuotaExhaustedError(
                    "quota reached",
                    retry_after_s=120.0,
                    is_daily_quota=True,
                    reset_at_utc="2026-12-24T12:00:00+00:00",
                    reset_ist="24 Dec 2026, 5:30 PM IST",
                )

            with mock.patch("agents.video_gen.providers.ai_code.complete", side_effect=quota_complete):
                with self.assertRaises(LLMQuotaExhaustedError):
                    p3._generate_html_with_retry(
                        scene={"id": 2, "visual_prompt": "v", "narration": "n"},
                        character=CharacterModel.build("friendly robot"),
                        duration_s=3.0,
                        width=1080,
                        height=1920,
                        html_file=html_file,
                        out_path=out_mp4,
                        fps=30,
                        user_id="user_99",
                    )
            self.assertEqual(quota_calls, ["user_99"])


if __name__ == "__main__":
    unittest.main()
