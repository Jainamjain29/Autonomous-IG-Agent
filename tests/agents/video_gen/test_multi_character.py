"""Tests for multi-character rendering in AICodeProvider, GoogleVideoProvider, and VideoGenAgent."""
from __future__ import annotations

import base64
import json
import struct
import sys
import tempfile
import unittest
import zlib
from pathlib import Path
from typing import Dict, List
from unittest import mock

repo_root = str(Path(__file__).resolve().parents[3])
if repo_root not in sys.path:
    sys.path.insert(0, repo_root)

import core.llm.gateway as gateway
from agents.video_gen.agent import VideoGenAgent
from agents.video_gen.providers import ai_code as ai_code_module
from agents.video_gen.providers import google_video as gv_module
from agents.video_gen.providers.ai_code import (
    AICodeProvider,
    check_scene_layout,
    make_character_token,
)
from agents.video_gen.providers.base import CharacterModel as LegacyCharacterModel
from agents.video_gen.providers.google_video import GoogleVideoProvider
from core.contracts import AgentTask, CharacterImage, CharacterModel as SpecCharacterModel, RunSpec
from core.testing import FakeLLM


def _make_png_bytes(width: int, height: int, rgba: tuple[int, int, int, int]) -> bytes:
    """Create a valid minimal RGBA PNG byte sequence with exact pixel dimensions."""
    def _chunk(chunk_type: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)

    raw_rows = bytearray()
    row = bytes(rgba) * width
    for _ in range(height):
        raw_rows.append(0)  # filter byte
        raw_rows.extend(row)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    idat = zlib.compress(bytes(raw_rows))
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


def _make_response(status_code: int = 200, json_data=None, content: bytes = b"", text: str = ""):
    resp = mock.MagicMock()
    resp.status_code = status_code
    resp.json.return_value = json_data if json_data is not None else {}
    resp.content = content
    resp.text = text
    return resp


NO_SVG_DESIGN_KIT = {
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
    "background_style": "Dark gradient studio",
    "line_weight": "3px crisp",
    "lighting": "Soft key light",
}


def _wrap_scene_html(body_inner: str) -> str:
    return f"""<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8">
  <style>
    body {{
      margin: 0; padding: 0; width: 1080px; height: 1920px;
      background: #0f172a; overflow: hidden; position: relative;
    }}
  </style>
</head>
<body>
  <div data-role="background" style="position:absolute;inset:0;background:#0f172a;"></div>
  {body_inner}
  <script>
    window.renderFrame = function(t) {{
      var el = document.querySelector('[data-role="subject"]');
      if (el) {{
        var dx = Math.sin(t * 3.0) * 18;
        var dy = Math.cos(t * 2.5) * 12;
        el.style.transform = 'translate(' + dx + 'px, ' + dy + 'px)';
      }}
    }};
  </script>
</body>
</html>"""


class TestAICodeMultiCharacter(unittest.TestCase):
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
                }
            },
        }
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.run_dir = Path(self.tmp_dir.name)
        self.agent_dir = self.run_dir / "video_gen"
        self.agent_dir.mkdir(parents=True, exist_ok=True)
        self.assets_dir = self.run_dir / "assets"
        self.assets_dir.mkdir(parents=True, exist_ok=True)

        # Create 2 characters x 3 distinct PNG images each (200x300 portrait)
        self.img_bytes: Dict[str, bytes] = {}
        specs = [
            ("maya", "Front", (255, 0, 0, 255)),
            ("maya", "Pointing", (255, 100, 0, 255)),
            ("maya", "Excited", (255, 200, 0, 255)),
            ("zeno", "Idle", (0, 200, 255, 255)),
            ("zeno", "Thinking", (0, 120, 255, 255)),
            ("zeno", "Celebrating", (0, 255, 120, 255)),
        ]
        self.paths: Dict[str, Path] = {}
        for cid, label, rgba in specs:
            key = f"{cid}:{label}"
            raw = _make_png_bytes(200, 300, rgba)
            p = self.assets_dir / f"{cid}_{label.lower()}.png"
            p.write_bytes(raw)
            self.img_bytes[key] = raw
            self.paths[key] = p

        self.characters: List[SpecCharacterModel] = [
            SpecCharacterModel(
                id="maya",
                name="Maya",
                description="Host in cobalt hoodie",
                images=[
                    CharacterImage(label="Front", path=str(self.paths["maya:Front"]), mime_type="image/png", sort_order=0),
                    CharacterImage(label="Pointing", path=str(self.paths["maya:Pointing"]), mime_type="image/png", sort_order=1),
                    CharacterImage(label="Excited", path=str(self.paths["maya:Excited"]), mime_type="image/png", sort_order=2),
                ],
            ),
            SpecCharacterModel(
                id="zeno",
                name="Zeno",
                description="Silver robot with cyan visor",
                images=[
                    CharacterImage(label="Idle", path=str(self.paths["zeno:Idle"]), mime_type="image/png", sort_order=0),
                    CharacterImage(label="Thinking", path=str(self.paths["zeno:Thinking"]), mime_type="image/png", sort_order=1),
                    CharacterImage(label="Celebrating", path=str(self.paths["zeno:Celebrating"]), mime_type="image/png", sort_order=2),
                ],
            ),
        ]

    def tearDown(self):
        self.tmp_dir.cleanup()
        gateway._AGENTS_CONFIG_CACHE = self._orig_config
        FakeLLM.reset()

    def test_exact_chosen_image_data_uri_per_scene_and_no_character_svg(self):
        # Plant a decoy cached character.svg to verify multi-char ignores it
        decoy_svg = self.agent_dir / "character.svg"
        decoy_svg.write_text("<svg><circle cx='10' cy='10' r='5'/></svg>", encoding="utf-8")

        provider = AICodeProvider()
        empty_legacy = LegacyCharacterModel.build(description="", reference_image=None)

        self.fake.set_response("video_gen", NO_SVG_DESIGN_KIT)
        provider.prepare(
            run_ctx={
                "run_dir": str(self.run_dir),
                "agent_dir": self.agent_dir,
                "characters": self.characters,
            },
            character=empty_legacy,
        )
        # Design kit must NOT request character_svg
        kit_prompt = json.dumps(self.fake.recorded_calls[0]["messages"])
        self.assertNotIn("character_svg", kit_prompt)
        self.assertEqual(provider.character_svg, "")
        self.assertEqual(provider.character_slot_content, "")

        # Scene 1: Maya (Pointing) + Zeno (Thinking)
        maya_tok = make_character_token("maya")
        zeno_tok = make_character_token("zeno")
        self.assertEqual(maya_tok, "{{CHAR_MAYA}}")
        self.assertEqual(zeno_tok, "{{CHAR_ZENO}}")

        html_scene1 = _wrap_scene_html(
            f'<div data-role="subject" style="position:absolute;left:120px;top:350px;width:300px;height:450px;">{maya_tok}</div>'
            f'<div style="position:absolute;left:500px;top:350px;width:300px;height:450px;">{zeno_tok}</div>'
        )
        # Scene 2: NO characters planned, LLM accidentally leaves {{CHAR_MAYA}} and {{CHARACTER}}
        html_scene2 = _wrap_scene_html(
            '<div data-role="subject" style="position:absolute;left:300px;top:400px;width:300px;height:300px;background:#3b82f6;"></div>'
            "{{CHAR_MAYA}}{{CHARACTER}}"
        )

        # Avoid slow video encoding in unit test while still testing real token replacement & prompts
        with mock.patch.object(ai_code_module, "check_scene_layout", return_value=[]) as mock_layout, \
             mock.patch.object(provider, "_render_html_to_mp4"), \
             mock.patch.object(ai_code_module, "probe_video", return_value=(3.0, 1080, 1920)):
            self.fake.set_response("video_gen", {"html": html_scene1})
            provider.generate(
                scene={
                    "id": 1,
                    "visual_prompt": "Maya points while Zeno thinks",
                    "narration": "Check this out",
                    "duration_hint_s": 3.0,
                    "characters": [
                        {"id": "maya", "image_label": "Pointing"},
                        {"id": "zeno", "image_label": "Thinking"},
                    ],
                },
                character=empty_legacy,
                out_path=self.agent_dir / "clips" / "scene_1.mp4",
            )
            scene1_prompt = json.dumps(self.fake.recorded_calls[-1]["messages"])
            self.assertIn("{{CHAR_MAYA}}", scene1_prompt)
            self.assertIn("{{CHAR_ZENO}}", scene1_prompt)
            self.assertIn("natural proportions", scene1_prompt)
            self.assertIn("x=65..960", scene1_prompt)
            self.assertEqual(mock_layout.call_args.kwargs["expected_character_ids"], ["maya", "zeno"])

            self.fake.set_response("video_gen", {"html": html_scene2})
            provider.generate(
                scene={
                    "id": 2,
                    "visual_prompt": "Abstract glowing timeline",
                    "narration": "Fast pacing",
                    "duration_hint_s": 3.0,
                    "characters": [],
                },
                character=empty_legacy,
                out_path=self.agent_dir / "clips" / "scene_2.mp4",
            )
            scene2_prompt = json.dumps(self.fake.recorded_calls[-1]["messages"])
            self.assertNotIn("{{CHAR_MAYA}}", scene2_prompt)
            self.assertNotIn("{{CHARACTER}}", scene2_prompt)
            self.assertNotIn("Maya", scene2_prompt)
            self.assertIsNone(mock_layout.call_args.kwargs["expected_character_ids"])

        rendered1 = (self.agent_dir / "scenes" / "1.html").read_text(encoding="utf-8")
        maya_b64 = base64.b64encode(self.img_bytes["maya:Pointing"]).decode("ascii")
        zeno_b64 = base64.b64encode(self.img_bytes["zeno:Thinking"]).decode("ascii")
        other_maya_b64 = base64.b64encode(self.img_bytes["maya:Front"]).decode("ascii")
        self.assertIn(f"data:image/png;base64,{maya_b64}", rendered1)
        self.assertIn(f"data:image/png;base64,{zeno_b64}", rendered1)
        self.assertNotIn(other_maya_b64, rendered1)
        self.assertIn('data-role="character"', rendered1)
        self.assertIn('data-character-id="maya"', rendered1)
        self.assertIn('data-character-id="zeno"', rendered1)
        self.assertIn("object-fit:contain", rendered1)
        self.assertNotIn("{{CHAR_MAYA}}", rendered1)
        self.assertNotIn("{{CHAR_ZENO}}", rendered1)

        rendered2 = (self.agent_dir / "scenes" / "2.html").read_text(encoding="utf-8")
        self.assertNotIn("{{CHAR_MAYA}}", rendered2)
        self.assertNotIn("{{CHARACTER}}", rendered2)
        self.assertNotIn("data-character-id", rendered2)
        self.assertNotIn("<circle cx='10'", rendered2)

    def test_chromium_layout_check_flags_character_issues_and_passes_valid(self):
        maya_b64 = base64.b64encode(self.img_bytes["maya:Front"]).decode("ascii")
        data_uri = f"data:image/png;base64,{maya_b64}"

        def _img_html(style: str, extra: str = "", char_id: str = "maya", overlay: str = "") -> str:
            return f"""<!DOCTYPE html>
<html>
<head><meta charset="utf-8"><style>body{{margin:0;width:1080px;height:1920px;background:#0f172a;overflow:hidden;position:relative;}}</style></head>
<body>
  <div data-role="background" style="position:absolute;inset:0;background:#0f172a;"></div>
  <div id="wrap" data-role="subject" style="position:absolute;left:200px;top:350px;width:300px;height:450px;">
    <img src="{data_uri}" data-role="character" data-character-id="{char_id}" style="{style}" {extra} />
  </div>
  {overlay}
  <script>
    window.renderFrame = function(t) {{
      var w = document.getElementById('wrap');
      if (w) {{
        var dx = Math.sin(t * 3.0) * 20;
        var dy = Math.cos(t * 2.5) * 15;
        w.style.transform = 'translate(' + dx + 'px, ' + dy + 'px)';
      }}
    }};
  </script>
</body></html>"""

        # 1. Valid character -> no character violations
        valid_html = _img_html("width:100%;height:100%;object-fit:contain;display:block;")
        v_valid = check_scene_layout(valid_html, duration_s=2.0, expected_character_ids=["maya"])
        char_v = [v for v in v_valid if 'character "maya"' in v]
        self.assertEqual(char_v, [], f"Unexpected character violations: {char_v}")

        # 2. Missing planned character
        v_missing = check_scene_layout(valid_html, duration_s=2.0, expected_character_ids=["zeno"])
        self.assertTrue(any('character "zeno" is missing' in v for v in v_missing), v_missing)

        # 3. Covered / occluded character by non-transparent overlay
        overlay = '<div style="position:absolute;left:150px;top:300px;width:500px;height:600px;background:rgba(255,0,0,0.9);z-index:50;"></div>'
        occluded_html = _img_html("width:100%;height:100%;object-fit:contain;display:block;", overlay=overlay)
        v_occ = check_scene_layout(occluded_html, duration_s=2.0, expected_character_ids=["maya"])
        self.assertTrue(any("covered/occluded" in v for v in v_occ), v_occ)

        # 4. Out-of-bounds character (enters left margin x < 65)
        oob_html = valid_html.replace("left:200px;top:350px;", "left:10px;top:350px;")
        v_oob = check_scene_layout(oob_html, duration_s=2.0, expected_character_ids=["maya"])
        self.assertTrue(any("outside safe area" in v for v in v_oob), v_oob)

        # 5. Distorted aspect ratio (non-uniform transform scale)
        distorted_transform_html = _img_html(
            "width:100%;height:100%;object-fit:contain;display:block;transform:scale(1.8, 1.0);"
        )
        v_dist_t = check_scene_layout(distorted_transform_html, duration_s=2.0, expected_character_ids=["maya"])
        self.assertTrue(any("aspect ratio distorted" in v for v in v_dist_t), v_dist_t)

        # 6. Distorted aspect ratio (object-fit: fill with mismatched dimensions)
        distorted_fill_html = _img_html("width:500px;height:200px;object-fit:fill;display:block;")
        v_dist_f = check_scene_layout(distorted_fill_html, duration_s=2.0, expected_character_ids=["maya"])
        self.assertTrue(any("aspect ratio distorted" in v for v in v_dist_f), v_dist_f)


class TestGoogleVideoMultiCharacter(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.run_dir = Path(self.tmp_dir.name)
        self.agent_dir = self.run_dir / "video_gen"
        self.agent_dir.mkdir(parents=True, exist_ok=True)
        self.assets_dir = self.run_dir / "assets"
        self.assets_dir.mkdir(parents=True, exist_ok=True)

        self.chars: List[SpecCharacterModel] = []
        self.raw_by_key: Dict[str, bytes] = {}
        for cid, name in [("maya", "Maya"), ("zeno", "Zeno"), ("nova", "Nova")]:
            imgs = []
            for idx, lbl in enumerate(["Front", "Side", "Action", "Extra"]):
                raw = _make_png_bytes(64, 64, (idx * 60, len(cid) * 30, 180, 255))
                p = self.assets_dir / f"{cid}_{lbl.lower()}.png"
                p.write_bytes(raw)
                self.raw_by_key[f"{cid}:{lbl}"] = raw
                imgs.append(CharacterImage(label=lbl, path=str(p), mime_type="image/png", sort_order=idx))
            self.chars.append(SpecCharacterModel(id=cid, name=name, description=f"{name} character", images=imgs))

    def tearDown(self):
        self.tmp_dir.cleanup()

    @mock.patch("agents.video_gen.providers.google_video.probe_video", return_value=(5.0, 1080, 1920))
    @mock.patch("agents.video_gen.providers.google_video.requests.post")
    @mock.patch("agents.video_gen.providers.google_video.requests.get")
    def test_multi_char_images_caps_no_deprecated_tag_no_safety_override(self, mock_get, mock_post, mock_probe):
        encoded_vid = base64.b64encode(b"fake-mp4").decode("ascii")
        mock_get.return_value = _make_response(200, json_data={"models": [{"name": "models/gemini-omni-1.2-flash"}]})
        mock_post.return_value = _make_response(
            200,
            json_data={"steps": [{"type": "model_output", "content": [{"type": "video", "data": encoded_vid}]}]},
        )

        with mock.patch.object(gv_module, "_resolve_gemini_api_key", return_value="fake-key"):
            provider = GoogleVideoProvider(cost_cap_usd=20.0)
            provider.prepare(
                run_ctx={"run_dir": str(self.run_dir), "characters": self.chars},
                character=LegacyCharacterModel.build(description=""),
            )

            # Scene 1: 3 characters each with 4 images -> capped to 2 chars x 3 images = 6 images max
            provider.generate(
                scene={
                    "id": 1,
                    "visual_prompt": "Group demo",
                    "duration_hint_s": 5,
                    "characters": [
                        {"id": "maya", "image_label": "Action"},
                        {"id": "zeno", "image_label": "Side"},
                        {"id": "nova", "image_label": "Front"},
                    ],
                },
                character=LegacyCharacterModel.build(description=""),
                out_path=self.agent_dir / "1.mp4",
            )
            body1 = mock_post.call_args[1]["json"]
            self.assertNotIn("safety_settings", body1)
            inputs1 = body1["input"]
            self.assertIsInstance(inputs1, list)
            img_inputs = [item for item in inputs1 if item.get("type") == "image"]
            text_inputs = [item for item in inputs1 if item.get("type") == "text"]
            self.assertEqual(len(img_inputs), 6)  # 2 chars * 3 images max
            self.assertEqual(len(text_inputs), 1)
            # Images MUST come BEFORE text prompt
            self.assertEqual(inputs1[-1]["type"], "text")
            # Chosen pose prioritized first for each character
            self.assertEqual(img_inputs[0]["data"], base64.b64encode(self.raw_by_key["maya:Action"]).decode("ascii"))
            self.assertEqual(img_inputs[3]["data"], base64.b64encode(self.raw_by_key["zeno:Side"]).decode("ascii"))
            # Natural-language description, NO deprecated <IMAGE_REF_0> tag
            prompt_text = text_inputs[0]["text"]
            self.assertIn("Maya", prompt_text)
            self.assertIn("Zeno", prompt_text)
            self.assertIn("Action", prompt_text)
            self.assertIn("Side", prompt_text)
            self.assertNotIn("<IMAGE_REF_", prompt_text)
            # Notes recorded about capping
            notes1 = provider.last_scene_notes.get(1, [])
            self.assertTrue(any("capped characters from 3 to 2" in n.lower() for n in notes1), notes1)
            self.assertTrue(any("capped reference images for character 'maya'" in n.lower() for n in notes1), notes1)
            self.assertTrue(any("capped reference images for character 'zeno'" in n.lower() for n in notes1), notes1)

            # Scene 2: no characters -> plain text prompt, no image inputs
            provider.generate(
                scene={
                    "id": 2,
                    "visual_prompt": "City skyline timelapse",
                    "duration_hint_s": 5,
                    "characters": [],
                },
                character=LegacyCharacterModel.build(description=""),
                out_path=self.agent_dir / "2.mp4",
            )
            body2 = mock_post.call_args[1]["json"]
            self.assertIsInstance(body2["input"], str)
            self.assertNotIn("safety_settings", body2)
            self.assertIn("Scene: City skyline timelapse", body2["input"])
            self.assertEqual(provider.last_scene_notes.get(2), [])

    @mock.patch("agents.video_gen.agent._load_video_settings", return_value={})
    @mock.patch("agents.video_gen.providers.google_video._resolve_gemini_api_key", return_value="fake-key")
    @mock.patch("agents.video_gen.providers.google_video.probe_video", return_value=(5.0, 1080, 1920))
    @mock.patch("agents.video_gen.agent.probe_video", return_value=(5.0, 1080, 1920))
    @mock.patch("agents.video_gen.providers.google_video.requests.post")
    @mock.patch("agents.video_gen.providers.google_video.requests.get")
    def test_video_gen_agent_records_capping_notes_in_clips_json(
        self, mock_get, mock_post, mock_agent_probe, mock_gv_probe, mock_key, mock_settings
    ):
        encoded_vid = base64.b64encode(b"fake-mp4").decode("ascii")
        mock_get.return_value = _make_response(200, json_data={"models": [{"name": "models/gemini-omni-1.2-flash"}]})
        mock_post.return_value = _make_response(
            200,
            json_data={"steps": [{"type": "model_output", "content": [{"type": "video", "data": encoded_vid}]}]},
        )

        # Write content/plan.json
        content_dir = self.run_dir / "content"
        content_dir.mkdir(parents=True, exist_ok=True)
        plan = {
            "scenes": [
                {
                    "id": 1,
                    "visual_prompt": "Three characters meeting",
                    "duration_hint_s": 5.0,
                    "characters": [
                        {"id": "maya", "image_label": "Front"},
                        {"id": "zeno", "image_label": "Front"},
                        {"id": "nova", "image_label": "Front"},
                    ],
                }
            ]
        }
        (content_dir / "plan.json").write_text(json.dumps(plan), encoding="utf-8")

        spec = RunSpec(
            mode="generate",
            topic="Trio",
            video_engine="google_video",
            characters=self.chars,
        )
        task = AgentTask(run_id="r_multi", run_dir=str(self.run_dir), spec=spec)
        res = VideoGenAgent().run(task)
        self.assertEqual(res.status, "ok", res.error)

        clips_data = json.loads((self.agent_dir / "clips.json").read_text(encoding="utf-8"))
        clip_notes = clips_data["clips"][0].get("notes", [])
        self.assertTrue(any("capped characters from 3 to 2" in n.lower() for n in clip_notes), clip_notes)


if __name__ == "__main__":
    unittest.main()
