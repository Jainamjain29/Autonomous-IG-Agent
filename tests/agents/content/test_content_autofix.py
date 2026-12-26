"""Small problems in an AI plan must not fail a Reel (both seen live on 27 Dec 2026)."""
import json
import tempfile
import unittest
from pathlib import Path

from agents.content.agent import ContentAgent
from agents.content.validator import autofix_plan, validate_plan
from core.contracts import AgentTask, RunSpec
from core.testing import FakeLLM


def make_plan(narrations):
    return {
        "title": "T", "topic": "T", "hook": "different", "script": " ".join(narrations),
        "scenes": [
            {"id": 9, "narration": n, "visual_prompt": "v", "duration_hint_s": 1}
            for n in narrations
        ],
        "caption": "Hello", "hashtags": ["#a"],
        "platform_text": {
            "instagram": {"caption": "Hello"},
            "youtube": {"title": "T", "description": "D"},
        },
    }


class TestContentAutofix(unittest.TestCase):
    def test_slightly_short_plan_is_accepted(self):
        plan = autofix_plan(make_plan(["one two three four five six seven eight nine ten"] * 6), "generate")
        self.assertLess(sum(s["duration_hint_s"] for s in plan["scenes"]), 30)
        self.assertEqual(validate_plan(plan, "generate"), [])

    def test_very_short_plan_is_still_rejected(self):
        plan = autofix_plan(make_plan(["one two"] * 3), "generate")
        self.assertTrue(validate_plan(plan, "generate"))

    def test_script_with_many_short_scenes_is_joined_word_for_word(self):
        lines = [f"Short script line number {i} for today." for i in range(13)]
        plan = autofix_plan(make_plan(lines), "script")
        self.assertLessEqual(len(plan["scenes"]), 8)
        self.assertEqual(" ".join(s["narration"] for s in plan["scenes"]), " ".join(lines))
        self.assertEqual(validate_plan(plan, "script", expected_script=" ".join(lines)), [])

    def test_too_long_script_fails_plainly_without_ai_retry(self):
        script = " ".join(f"This is long script sentence number {i} with ten words." for i in range(30))
        fake = FakeLLM.get_instance()
        calls = []

        def call(agent, model, messages, expect_json=False):
            calls.append(1)
            return json.dumps(make_plan([script])), 1, 1

        fake.call = call
        try:
            with tempfile.TemporaryDirectory() as tmp:
                task = AgentTask(run_id="r", run_dir=tmp, spec=RunSpec(mode="script", script=script))
                result = ContentAgent(provider="fake").run(task)
        finally:
            del fake.call
        self.assertEqual(result.status, "failed")
        self.assertIn("Your script is too long", result.error)
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
