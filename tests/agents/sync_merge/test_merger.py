"""Unit tests for VideoMerger: trim, slow+freeze, 1080x1920 blur-fill, and assembly."""
import tempfile
import unittest
from pathlib import Path

from core.testing import make_tiny_mp4
from agents.sync_merge.merger import VideoMerger
from agents.sync_merge.subtitles import SubtitleChunk, TimedWord, generate_ass_content
from agents.sync_merge.tts import FakeTTSProvider


class TestVideoMerger(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp_dir.name)
        self.merger = VideoMerger()

    def tearDown(self):
        self.tmp_dir.cleanup()

    def test_fit_clip_trim_case(self):
        # Clip L = 3.0s, Target T = 2.0s -> trim to 2.0s
        src = self.tmp_path / "long.mp4"
        out = self.tmp_path / "trimmed.mp4"
        make_tiny_mp4(src, w=64, h=64, seconds=3.0)

        self.merger.fit_clip_to_duration(src, target_duration_s=2.0, output_path=out)
        self.assertTrue(out.exists())
        dur = self.merger.probe_duration(out)
        self.assertAlmostEqual(dur, 2.0, delta=0.15)
        self.assertEqual(
            set(self.merger.last_fit_stats.keys()),
            {"clip_duration_s", "target_duration_s", "slow_factor", "freeze_s"},
        )
        self.assertAlmostEqual(self.merger.last_fit_stats["target_duration_s"], 2.0, delta=0.05)
        self.assertAlmostEqual(self.merger.last_fit_stats["clip_duration_s"], 3.0, delta=0.15)
        self.assertEqual(self.merger.last_fit_stats["slow_factor"], 1.0)
        self.assertEqual(self.merger.last_fit_stats["freeze_s"], 0.0)

    def test_fit_clip_slow_case(self):
        # Clip L = 2.0s, Target T = 2.4s -> T/L = 1.2x <= 1.5x -> slow down without freeze
        src = self.tmp_path / "src_slow.mp4"
        out = self.tmp_path / "slowed.mp4"
        make_tiny_mp4(src, w=64, h=64, seconds=2.0)

        self.merger.fit_clip_to_duration(src, target_duration_s=2.4, output_path=out)
        self.assertTrue(out.exists())
        dur = self.merger.probe_duration(out)
        self.assertAlmostEqual(dur, 2.4, delta=0.2)

    def test_fit_clip_exact_1_5x_boundary(self):
        # Clip L = 2.0s, Target T = 3.0s -> T/L = exactly 1.5x -> slow down 1.5x, 0 freeze
        src = self.tmp_path / "src_1_5x.mp4"
        out = self.tmp_path / "exact_1_5x.mp4"
        make_tiny_mp4(src, w=64, h=64, seconds=2.0)

        self.merger.fit_clip_to_duration(src, target_duration_s=3.0, output_path=out)
        self.assertTrue(out.exists())
        dur = self.merger.probe_duration(out)
        self.assertAlmostEqual(dur, 3.0, delta=0.2)

    def test_fit_clip_slow_plus_freeze_case_and_no_loop_guard(self):
        # Clip L = 1.0s, Target T = 2.5s -> T/L = 2.5 > 1.5x.
        # Must slow down to 1.5s, then freeze last frame for remaining 1.0s. Never loop.
        src = self.tmp_path / "short.mp4"
        out = self.tmp_path / "freeze.mp4"
        make_tiny_mp4(src, w=64, h=64, seconds=1.0)

        self.merger.fit_clip_to_duration(src, target_duration_s=2.5, output_path=out)
        self.assertTrue(out.exists())
        dur = self.merger.probe_duration(out)
        self.assertAlmostEqual(dur, 2.5, delta=0.2)
        self.assertEqual(self.merger.last_fit_stats["slow_factor"], 1.5)
        self.assertAlmostEqual(self.merger.last_fit_stats["clip_duration_s"], 1.0, delta=0.15)
        self.assertAlmostEqual(self.merger.last_fit_stats["target_duration_s"], 2.5, delta=0.05)
        self.assertAlmostEqual(self.merger.last_fit_stats["freeze_s"], 1.0, delta=0.2)

    def test_blur_fill_1080x1920(self):
        # 16:9 landscape source clip (e.g. 192x108)
        src = self.tmp_path / "landscape.mp4"
        out = self.tmp_path / "filled_1080x1920.mp4"
        make_tiny_mp4(src, w=192, h=108, seconds=1.0)

        self.merger.blur_fill_1080x1920(src, out)
        self.assertTrue(out.exists())

        # Probe resolution using ffmpeg
        p_str = str(out).replace("\\", "/")
        import subprocess, re
        res = subprocess.run([self.merger.ffmpeg_exe, "-i", p_str], capture_output=True, text=True)
        m = re.search(r"Stream.*Video.* (\d{3,4})x(\d{3,4})", res.stderr)
        self.assertIsNotNone(m)
        self.assertEqual(m.group(1), "1080")
        self.assertEqual(m.group(2), "1920")

    def test_assemble_final_reel_output_parameters(self):
        vid = self.tmp_path / "v.mp4"
        aud = self.tmp_path / "a.mp3"
        ass = self.tmp_path / "subtitles.ass"
        out = self.tmp_path / "final_video.mp4"

        make_tiny_mp4(vid, w=1080, h=1920, seconds=2.0)
        FakeTTSProvider(fixed_duration_s=2.0).generate_voiceover("Test speech", aud)

        chunks = [
            SubtitleChunk(
                chunk_index=1,
                scene_id=1,
                words=[TimedWord("Test", 0.0, 0.9), TimedWord("speech", 0.9, 1.8)],
                start_s=0.0,
                end_s=1.8,
                text="Test speech",
            )
        ]
        ass.write_text(generate_ass_content(chunks), encoding="utf-8")

        self.merger.assemble_final_reel(
            video_path=vid,
            audio_path=aud,
            ass_path=ass,
            output_path=out,
            target_duration_s=2.0,
        )

        self.assertTrue(out.exists())
        dur = self.merger.probe_duration(out)
        self.assertAlmostEqual(dur, 2.0, delta=0.15)


if __name__ == "__main__":
    unittest.main()
