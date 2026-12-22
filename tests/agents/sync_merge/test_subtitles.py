"""Unit tests for subtitles, word clamping, chunking, and SRT/ASS generation."""
import unittest

from agents.sync_merge.subtitles import (
    FakeTranscriber,
    TimedWord,
    WhisperTranscriber,
    clamp_words_to_scene,
    chunk_scene_words,
    format_ass_timestamp,
    format_srt_timestamp,
    generate_ass_content,
    generate_srt_content,
)


class TestSubtitles(unittest.TestCase):
    def test_timestamp_formatting(self):
        self.assertEqual(format_srt_timestamp(0.0), "00:00:00,000")
        self.assertEqual(format_srt_timestamp(65.123), "00:01:05,123")
        self.assertEqual(format_ass_timestamp(0.0), "0:00:00.00")
        self.assertEqual(format_ass_timestamp(65.126), "0:01:05.13")

    def test_clamp_words_to_scene(self):
        words = [
            TimedWord(word="before", start_s=-0.5, end_s=0.2),
            TimedWord(word="middle", start_s=1.0, end_s=1.8),
            TimedWord(word="after", start_s=2.8, end_s=3.5),
        ]
        clamped = clamp_words_to_scene(words, scene_start_s=0.0, scene_end_s=2.5)

        self.assertEqual(clamped[0].start_s, 0.0)
        self.assertEqual(clamped[0].end_s, 0.2)
        self.assertEqual(clamped[1].start_s, 1.0)
        self.assertEqual(clamped[1].end_s, 1.8)
        self.assertEqual(clamped[2].start_s, 2.5)
        self.assertEqual(clamped[2].end_s, 2.5)

    def test_chunking_word_bounds_and_pause_breaks(self):
        # 6 words with a pause > 0.35s between word 2 and word 3
        words = [
            TimedWord("First", 0.0, 0.3),
            TimedWord("second", 0.3, 0.6),      # pause to next: 1.1 - 0.6 = 0.5s > 0.35s -> break here!
            TimedWord("third", 1.1, 1.4),
            TimedWord("fourth", 1.4, 1.7),
            TimedWord("fifth", 1.7, 2.0),
            TimedWord("sixth", 2.0, 2.3),
        ]
        chunks = chunk_scene_words(words, scene_id="s1")
        # First chunk has 2 words (broken on pause)
        self.assertEqual(len(chunks[0].words), 2)
        self.assertEqual(chunks[0].text, "First second")
        # Second chunk has the remaining 4 words
        self.assertEqual(len(chunks[1].words), 4)
        self.assertEqual(chunks[1].text, "third fourth fifth sixth")

    def test_chunking_sentence_end_break(self):
        words = [
            TimedWord("Hello", 0.0, 0.3),
            TimedWord("world.", 0.3, 0.6),    # ends with period and len >= 2 -> break
            TimedWord("How", 0.65, 0.9),
            TimedWord("are", 0.9, 1.1),
            TimedWord("you?", 1.1, 1.4),
        ]
        chunks = chunk_scene_words(words, scene_id=1)
        self.assertEqual(len(chunks), 2)
        self.assertEqual(chunks[0].text, "Hello world.")
        self.assertEqual(chunks[1].text, "How are you?")

    def test_srt_and_ass_generation_with_highlights(self):
        words = [
            TimedWord("Build", 0.0, 0.4),
            TimedWord("fast", 0.4, 0.8),
            TimedWord("reels.", 0.8, 1.2),
        ]
        chunks = chunk_scene_words(words, scene_id=1)

        # 1. SRT output
        srt = generate_srt_content(chunks)
        self.assertIn("1\n00:00:00,000 --> 00:00:01,200\nBuild fast reels.\n", srt)

        # 2. ASS output with word-level highlight tags
        ass = generate_ass_content(chunks)
        self.assertIn("[Script Info]", ass)
        self.assertIn("PlayResX: 1080", ass)
        self.assertIn("PlayResY: 1920", ass)
        self.assertIn("Style: Default,Arial,52", ass)
        self.assertIn("Alignment, MarginL, MarginR, MarginV", ass)
        # Verify highlight tags present
        self.assertIn(r"{\c&H00FFFF&}Build{\c&HFFFFFF&} fast reels.", ass)
        self.assertIn(r"Build {\c&H00FFFF&}fast{\c&HFFFFFF&} reels.", ass)
        self.assertIn(r"Build fast {\c&H00FFFF&}reels.{\c&HFFFFFF&}", ass)

    def test_whisper_transcriber_lazy_load(self):
        wt = WhisperTranscriber()
        self.assertIsNone(wt._model)


if __name__ == "__main__":
    unittest.main()
