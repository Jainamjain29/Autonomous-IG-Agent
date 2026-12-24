"""Tests for multi-character contracts, ContentAgent prompts, validation, and legacy compat."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List

repo_root = str(Path(__file__).resolve().parents[3])
if repo_root not in sys.path:
    sys.path.insert(0, repo_root)

from agents.content.agent import ContentAgent
from agents.content.prompts import build_generate_prompt
from agents.content.validator import validate_plan
from core.contracts import AgentTask, CharacterImage, CharacterModel, RunSpec
from core.runfolder import create_run
from core.testing import FakeLLM


def _two_characters() -> List[CharacterModel]:
    return [
        CharacterModel(
            id="maya",
            name="Maya",
            description="Tech host in a cobalt hoodie",
            images=[
                CharacterImage(label="Front", path="/assets/maya_front.png", mime_type="image/png", sort_order=0),
                CharacterImage(label="Pointing", path="/assets/maya_pointing.png", mime_type="image/png", sort_order=1),
                CharacterImage(label="Excited", path="/assets/maya_excited.png", mime_type="image/png", sort_order=2),
            ],
        ),
        CharacterModel(
            id="zeno",
            name="Zeno",
            description="Compact silver AI robot with cyan visor",
            images=[
                CharacterImage(label="Idle", path="/assets/zeno_idle.png", mime_type="image/png", sort_order=0),
                CharacterImage(label="Thinking", path="/assets/zeno_thinking.png", mime_type="image/png", sort_order=1),
                CharacterImage(label="Celebrating", path="/assets/zeno_celebrating.png", mime_type="image/png", sort_order=2),
            ],
        ),
    ]


def _make_plan(scenes: List[Dict[str, Any]]) -> Dict[str, Any]:
    hook = scenes[0]["narration"]
    script = " ".join(s["narration"] for s in scenes)
    return {
        "title": "AI Assistants Compared",
        "topic": "AI Assistants",
        "hook": hook,
        "script": script,
        "scenes": scenes,
        "caption": "See how Maya and Zeno break down modern AI workflows.",
        "hashtags": ["#AI", "#Tech", "#StreamOvate"],
        "platform_text": {
            "instagram": {
                "caption": "See how Maya and Zeno break down modern AI workflows.",
            },
            "youtube": {
                "title": "AI Assistants Compared",
                "description": "Quick vertical breakdown of AI assistants.",
            },
        },
    }


def _base_scenes() -> List[Dict[str, Any]]:
    return [
        {
            "id": 1,
            "narration": "Today we are testing two completely different creative workflows for building vertical videos fast.",
            "visual_prompt": "Maya waves at the camera inside a clean dark studio.",
            "duration_hint_s": 6.5,
        },
        {
            "id": 2,
            "narration": "First look closely at how automated timelines organize narration beats without any manual slicing.",
            "visual_prompt": "Abstract glowing timeline bars arranging themselves cleanly.",
            "duration_hint_s": 6.5,
        },
        {
            "id": 3,
            "narration": "Zeno carefully analyzes the pacing and spots every slow moment before final rendering starts.",
            "visual_prompt": "Zeno inspects floating geometric charts with a cyan visor glow.",
            "duration_hint_s": 6.5,
        },
        {
            "id": 4,
            "narration": "Together they easily cut editing time in half while keeping every single frame sharp.",
            "visual_prompt": "Maya and Zeno celebrate beside a sleek vertical render preview.",
            "duration_hint_s": 6.5,
        },
        {
            "id": 5,
            "narration": "Follow StreamOvate today for practical breakdowns of tools that speed up real creative work.",
            "visual_prompt": "Clean minimal dark gradient closing frame with subtle motion.",
            "duration_hint_s": 6.5,
        },
    ]


class TestCoreCharacterContracts(unittest.TestCase):
    def test_character_image_and_model_round_trip_and_lookup(self):
        char = CharacterModel.from_dict(
            {
                "id": "maya",
                "name": "Maya",
                "description": "Host",
                "images": [
                    {"label": "Excited", "path": "maya_e.png", "sort_order": 2},
                    {"label": "Front", "path": "maya_f.png", "sort_order": 0},
                    {"label": "Side", "path": "maya_s.png", "sort_order": 1},
                ],
            }
        )
        self.assertEqual([img.label for img in char.images], ["Front", "Side", "Excited"])
        # Case-insensitive match
        self.assertEqual(char.get_image("sIdE").path, "maya_s.png")
        # Fallback to first image when unset or missing
        self.assertEqual(char.get_image(None).path, "maya_f.png")
        self.assertEqual(char.get_image("nonexistent").path, "maya_f.png")
        # Round-trip serialization
        restored = CharacterModel.from_dict(char.to_dict())
        self.assertEqual(restored, char)

    def test_runspec_multi_character_and_legacy_compat(self):
        # Empty spec -> no characters
        empty_spec = RunSpec(mode="generate", topic="Clouds")
        self.assertEqual(empty_spec.resolved_characters(), [])

        # Legacy single-character spec -> synthetic char_1
        legacy_spec = RunSpec.from_dict(
            {
                "mode": "character",
                "topic": "Wi-Fi",
                "character_text": "Friendly blue robot",
                "character_image": "/tmp/robot.png",
            }
        )
        resolved = legacy_spec.resolved_characters()
        self.assertEqual(len(resolved), 1)
        self.assertEqual(resolved[0].id, "char_1")
        self.assertEqual(resolved[0].description, "Friendly blue robot")
        self.assertEqual(resolved[0].get_image("front").path, "/tmp/robot.png")

        # Multi-character spec overrides legacy fields in resolved_characters()
        chars = _two_characters()
        multi_spec = RunSpec.from_dict(
            {
                "mode": "generate",
                "topic": "AI",
                "character_text": "Legacy ignored",
                "characters": [c.to_dict() for c in chars],
            }
        )
        self.assertEqual([c.id for c in multi_spec.resolved_characters()], ["maya", "zeno"])
        round_tripped = RunSpec.from_dict(multi_spec.to_dict())
        self.assertEqual(round_tripped.resolved_characters(), chars)


class TestContentMultiCharacter(unittest.TestCase):
    def setUp(self):
        FakeLLM.reset()
        self.tmp_dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.base_dir = Path(self.tmp_dir.name)
        os.environ["LLM_PROVIDER"] = "fake"

    def tearDown(self):
        FakeLLM.reset()
        self.tmp_dir.cleanup()

    def _setup_run(self, spec: RunSpec):
        run_id = create_run(spec, base_dir=self.base_dir)
        run_dir = self.base_dir / run_id
        task = AgentTask(run_id=run_id, run_dir=str(run_dir), spec=spec)
        return run_id, run_dir, task

    def test_two_characters_three_images_selective_scene_assignment(self):
        chars = _two_characters()
        scenes = _base_scenes()
        scenes[0]["characters"] = [{"id": "maya", "image_label": "front"}]  # case-insensitive
        scenes[1]["characters"] = []  # explicitly no character
        scenes[2]["characters"] = [{"id": "zeno", "image_label": "Thinking"}]
        scenes[3]["characters"] = [
            {"id": "maya", "image_label": "Excited"},
            {"id": "zeno", "image_label": "Celebrating"},
        ]
        # scene 5 omits characters -> should normalize to []

        fake = FakeLLM.get_instance()
        fake.set_response("content", _make_plan(scenes))

        spec = RunSpec(mode="generate", topic="AI Assistants", characters=chars)
        _, run_dir, task = self._setup_run(spec)
        result = ContentAgent(provider="fake").run(task)

        self.assertEqual(result.status, "ok", result.error)
        plan = json.loads((run_dir / "content" / "plan.json").read_text(encoding="utf-8"))

        # Verify canonical label casing & selective omission
        self.assertEqual(plan["scenes"][0]["characters"], [{"id": "maya", "image_label": "Front"}])
        self.assertEqual(plan["scenes"][1]["characters"], [])
        self.assertEqual(plan["scenes"][2]["characters"], [{"id": "zeno", "image_label": "Thinking"}])
        self.assertEqual(
            plan["scenes"][3]["characters"],
            [
                {"id": "maya", "image_label": "Excited"},
                {"id": "zeno", "image_label": "Celebrating"},
            ],
        )
        self.assertEqual(plan["scenes"][4]["characters"], [])

        # Verify prompt included available characters and instructions not to force every scene
        sent_messages = fake.recorded_calls[0]["messages"]
        user_msg = sent_messages[1]["content"]
        self.assertIn("maya", user_msg)
        self.assertIn("zeno", user_msg)
        self.assertIn("Pointing", user_msg)
        self.assertIn("Thinking", user_msg)
        self.assertIn("Do NOT put a character in every scene", user_msg)

    def test_validator_rejects_unknown_character_id_and_unknown_image_label(self):
        chars = _two_characters()
        scenes_bad_id = _base_scenes()
        scenes_bad_id[0]["characters"] = [{"id": "ghost_char", "image_label": "Front"}]
        errs_id = validate_plan(
            _make_plan(scenes_bad_id),
            mode="generate",
            available_characters=chars,
            is_multi_character=True,
        )
        self.assertTrue(any("unknown character id" in e.lower() for e in errs_id), errs_id)

        scenes_bad_label = _base_scenes()
        scenes_bad_label[0]["characters"] = [{"id": "maya", "image_label": "Angry"}]
        errs_label = validate_plan(
            _make_plan(scenes_bad_label),
            mode="generate",
            available_characters=chars,
            is_multi_character=True,
        )
        self.assertTrue(any("unknown image_label" in e.lower() for e in errs_label), errs_label)

        # Max 3 characters per scene
        four_chars = chars + [
            CharacterModel(id="c3", name="C3", images=[CharacterImage(label="Front", path="c3.png")]),
            CharacterModel(id="c4", name="C4", images=[CharacterImage(label="Front", path="c4.png")]),
        ]
        scenes_too_many = _base_scenes()
        scenes_too_many[0]["characters"] = [
            {"id": "maya", "image_label": "Front"},
            {"id": "zeno", "image_label": "Idle"},
            {"id": "c3", "image_label": "Front"},
            {"id": "c4", "image_label": "Front"},
        ]
        errs_cap = validate_plan(
            _make_plan(scenes_too_many),
            mode="generate",
            available_characters=four_chars,
            is_multi_character=True,
        )
        self.assertTrue(any("maximum allowed is 3" in e.lower() for e in errs_cap), errs_cap)

    def test_content_agent_repairs_invalid_character_reference(self):
        from unittest import mock

        chars = _two_characters()
        bad_scenes = _base_scenes()
        bad_scenes[0]["characters"] = [{"id": "maya", "image_label": "InvalidPose"}]

        good_scenes = _base_scenes()
        good_scenes[0]["characters"] = [{"id": "maya", "image_label": "Pointing"}]
        good_scenes[1]["characters"] = []

        class _Resp:
            def __init__(self, data: Dict[str, Any]):
                self.data = data
                self.text = json.dumps(data)

        spec = RunSpec(mode="generate", topic="AI Assistants", characters=chars)
        _, run_dir, task = self._setup_run(spec)
        with mock.patch(
            "agents.content.agent.llm.complete",
            side_effect=[_Resp(_make_plan(bad_scenes)), _Resp(_make_plan(good_scenes))],
        ) as mock_complete:
            result = ContentAgent(provider="fake").run(task)

        self.assertEqual(result.status, "ok", result.error)
        self.assertEqual(mock_complete.call_count, 2)
        plan = json.loads((run_dir / "content" / "plan.json").read_text(encoding="utf-8"))
        self.assertEqual(plan["scenes"][0]["characters"], [{"id": "maya", "image_label": "Pointing"}])

    def test_empty_characters_has_no_character_prompt_or_refs(self):
        prompt = build_generate_prompt("Space Facts", characters=[])
        self.assertNotIn("Available Characters", prompt)
        self.assertNotIn("image_labels", prompt)

        fake = FakeLLM.get_instance()
        clean_scenes = _base_scenes()
        fake.set_response("content", _make_plan(clean_scenes))

        spec = RunSpec(mode="generate", topic="Space Facts", characters=[])
        _, run_dir, task = self._setup_run(spec)
        result = ContentAgent(provider="fake").run(task)
        self.assertEqual(result.status, "ok", result.error)
        self.assertNotIn("Available Characters", fake.recorded_calls[0]["messages"][1]["content"])

        plan = json.loads((run_dir / "content" / "plan.json").read_text(encoding="utf-8"))
        for s in plan["scenes"]:
            self.assertFalse(s.get("characters"))

        # Validator rejects stray characters when none configured
        stray_scenes = _base_scenes()
        stray_scenes[0]["characters"] = [{"id": "maya", "image_label": "Front"}]
        errs = validate_plan(_make_plan(stray_scenes), mode="generate", available_characters=[])
        self.assertTrue(any("no characters are configured" in e.lower() for e in errs), errs)

    def test_legacy_single_character_mode_backward_compat(self):
        desc = "Pip, a tiny amber lantern sprite"
        fake = FakeLLM.get_instance()
        fake.set_response("content", _make_plan(_base_scenes()))

        spec = RunSpec(mode="character", topic="Lighting", character_text=desc)
        _, run_dir, task = self._setup_run(spec)
        result = ContentAgent(provider="fake").run(task)

        self.assertEqual(result.status, "ok", result.error)
        plan = json.loads((run_dir / "content" / "plan.json").read_text(encoding="utf-8"))
        for s in plan["scenes"]:
            self.assertIn(desc, s["visual_prompt"])


if __name__ == "__main__":
    unittest.main()
