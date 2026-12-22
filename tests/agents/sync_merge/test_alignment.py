"""Unit tests for scene timing calculation."""
import unittest

from agents.sync_merge.alignment import calculate_cumulative_scene_timings


class TestSceneTimingAlignment(unittest.TestCase):
    def test_cumulative_windows_with_020_pauses(self):
        scene_ids = [1, 2, 3]
        measured_durations = [2.00, 3.50, 1.20]
        timings = calculate_cumulative_scene_timings(
            scene_ids=scene_ids,
            measured_durations_s=measured_durations,
            silence_duration_s=0.20,
        )

        self.assertEqual(len(timings), 3)

        # Scene 1: 2.00 + 0.20 = 2.20s [0.00 -> 2.20]
        self.assertEqual(timings[0]["scene_id"], 1)
        self.assertEqual(timings[0]["start_s"], 0.0)
        self.assertEqual(timings[0]["end_s"], 2.20)

        # Scene 2: 3.50 + 0.20 = 3.70s [2.20 -> 5.90]
        self.assertEqual(timings[1]["scene_id"], 2)
        self.assertEqual(timings[1]["start_s"], 2.20)
        self.assertEqual(timings[1]["end_s"], 5.90)

        # Scene 3: 1.20 + 0.20 = 1.40s [5.90 -> 7.30]
        self.assertEqual(timings[2]["scene_id"], 3)
        self.assertEqual(timings[2]["start_s"], 5.90)
        self.assertEqual(timings[2]["end_s"], 7.30)

    def test_mismatched_counts_raises_error(self):
        with self.assertRaises(ValueError):
            calculate_cumulative_scene_timings(scene_ids=[1, 2], measured_durations_s=[2.0])

    def test_invalid_duration_raises_error(self):
        with self.assertRaises(ValueError):
            calculate_cumulative_scene_timings(scene_ids=[1], measured_durations_s=[0.0])


if __name__ == "__main__":
    unittest.main()
