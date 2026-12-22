"""Unit tests for TTS providers, silence generation, and audio concatenation."""
import tempfile
import unittest
from pathlib import Path

from agents.sync_merge.merger import VideoMerger
from agents.sync_merge.tts import (
    EdgeTTSProvider,
    FakeTTSProvider,
    TTSProvider,
    concatenate_audio_files,
    generate_silence_audio,
)


class TestTTSProviders(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.out_dir = Path(self.tmp_dir.name)
        self.merger = VideoMerger()

    def tearDown(self):
        self.tmp_dir.cleanup()

    def test_fake_tts_generates_valid_audio(self):
        fake = FakeTTSProvider(fixed_duration_s=2.0)
        out_file = self.out_dir / "voice.mp3"
        result_path = fake.generate_voiceover(
            text="Hello world this is a test.",
            output_path=out_file,
            voice="en-IN-PrabhatNeural",
            rate="+5%",
        )

        self.assertEqual(result_path, out_file)
        self.assertTrue(out_file.exists())
        self.assertGreater(out_file.stat().st_size, 0)

        dur = self.merger.probe_duration(out_file)
        self.assertAlmostEqual(dur, 2.0, delta=0.2)
        self.assertEqual(len(fake.call_history), 1)
        self.assertEqual(fake.call_history[0]["voice"], "en-IN-PrabhatNeural")

    def test_edge_tts_default_voice_is_prabhat(self):
        provider = EdgeTTSProvider()
        self.assertEqual(provider.default_voice, "en-IN-PrabhatNeural")

    def test_generate_silence_audio_exact_duration(self):
        silence_file = self.out_dir / "silence.mp3"
        generate_silence_audio(0.20, silence_file)
        self.assertTrue(silence_file.exists())
        dur = self.merger.probe_duration(silence_file)
        self.assertAlmostEqual(dur, 0.20, delta=0.1)

    def test_concatenate_audio_files(self):
        a1 = self.out_dir / "a1.mp3"
        a2 = self.out_dir / "a2.mp3"
        out_concat = self.out_dir / "combined.mp3"

        FakeTTSProvider(fixed_duration_s=1.0).generate_voiceover("one", a1)
        generate_silence_audio(0.20, a2)

        concatenate_audio_files([a1, a2], out_concat)
        self.assertTrue(out_concat.exists())
        dur = self.merger.probe_duration(out_concat)
        self.assertAlmostEqual(dur, 1.20, delta=0.15)


if __name__ == "__main__":
    unittest.main()
