"""Unit tests for subtitles, word clamping, chunking, and SRT/ASS generation."""
import re
import unittest

from agents.sync_merge.subtitles import (
    FakeTranscriber,
    SubtitleChunk,
    TimedWord,
    WhisperTranscriber,
    align_words_to_script,
    clamp_words_to_scene,
    chunk_scene_words,
    format_ass_timestamp,
    format_srt_timestamp,
    generate_ass_content,
    generate_srt_content,
    hold_chunk_gaps,
    tokenize_script,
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

        # 2. ASS output with word-level highlight tags and Instagram-safe style
        ass = generate_ass_content(chunks)
        self.assertIn("[Script Info]", ass)
        self.assertIn("PlayResX: 1080", ass)
        self.assertIn("PlayResY: 1920", ass)
        self.assertIn("WrapStyle: 0", ass)
        self.assertIn("Alignment, MarginL, MarginR, MarginV", ass)

        style_line = next(l for l in ass.splitlines() if l.startswith("Style: Default,"))
        fields = style_line.split(",")
        self.assertEqual(fields[2], "72")    # Fontsize
        self.assertEqual(fields[7], "-1")    # Bold
        self.assertGreaterEqual(int(fields[16]), 5)  # Outline
        self.assertEqual(fields[17], "2")    # Shadow
        self.assertEqual(fields[18], "2")    # Alignment
        self.assertEqual(fields[19], "65")   # MarginL
        self.assertEqual(fields[20], "120")  # MarginR
        self.assertEqual(fields[21], "680")  # MarginV

        # Verify highlight tags present
        self.assertIn(r"{\c&H00FFFF&}Build{\c&HFFFFFF&} fast reels.", ass)
        self.assertIn(r"Build {\c&H00FFFF&}fast{\c&HFFFFFF&} reels.", ass)
        self.assertIn(r"Build fast {\c&H00FFFF&}reels.{\c&HFFFFFF&}", ass)

    def test_ass_enforces_max_two_lines_for_long_chunk(self):
        words = [
            TimedWord("StreamOvate", 0.0, 0.4),
            TimedWord("automatically", 0.4, 0.8),
            TimedWord("generates", 0.8, 1.2),
            TimedWord("workflows", 1.2, 1.6),
        ]
        chunks = chunk_scene_words(words, scene_id=1)
        ass = generate_ass_content(chunks)
        dialogue_lines = [l for l in ass.splitlines() if l.startswith("Dialogue:")]
        self.assertEqual(len(dialogue_lines), 4)
        for dl in dialogue_lines:
            text_field = dl.split(",,", 2)[-1]
            # Must split cleanly into exactly 2 lines (one \N)
            self.assertEqual(text_field.count(r"\N"), 1, f"Expected max 2 lines in: {text_field}")

    def test_hold_chunk_gaps(self):
        chunks = [
            SubtitleChunk(
                chunk_index=1,
                scene_id=1,
                words=[TimedWord("One", 0.0, 0.4)],
                start_s=0.0,
                end_s=0.4,
                text="One",
            ),
            # Gap from 0.4 to 1.0 = 0.6s (< 1.0s) -> should extend chunk 1 to 1.0
            SubtitleChunk(
                chunk_index=2,
                scene_id=1,
                words=[TimedWord("Two", 1.0, 1.4)],
                start_s=1.0,
                end_s=1.4,
                text="Two",
            ),
            # Gap from 1.4 to 2.6 = 1.2s (>= 1.0s) -> should NOT extend chunk 2
            SubtitleChunk(
                chunk_index=3,
                scene_id=1,
                words=[TimedWord("Three", 2.6, 3.0)],
                start_s=2.6,
                end_s=3.0,
                text="Three",
            ),
            # Last chunk of scene 1 ends at 3.0, scene 1 ends at 4.0 -> hold to 4.0
            SubtitleChunk(
                chunk_index=4,
                scene_id=2,
                words=[TimedWord("Four", 4.0, 4.5)],
                start_s=4.0,
                end_s=4.5,
                text="Four",
            ),
            # Scene 2 ends at 5.2 -> hold chunk 4 to 5.2
        ]
        scene_timings = [
            {"scene_id": 1, "start_s": 0.0, "end_s": 4.0},
            {"scene_id": 2, "start_s": 4.0, "end_s": 5.2},
        ]

        held = hold_chunk_gaps(chunks, scene_timings, max_gap_s=1.0)
        self.assertEqual(len(held), 4)
        self.assertEqual(held[0].end_s, 1.0)   # extended (< 1.0s gap)
        self.assertEqual(held[1].end_s, 1.4)   # untouched (>= 1.0s gap)
        self.assertEqual(held[2].end_s, 4.0)   # last cue of scene 1 held to scene end
        self.assertEqual(held[3].end_s, 5.2)   # last cue of scene 2 held to scene end

        # Verify no overlap anywhere
        for i in range(len(held) - 1):
            self.assertLessEqual(held[i].end_s, held[i + 1].start_s)

    def test_align_words_to_script_compound_and_interpolation(self):
        # Compound split + casing/punctuation
        whisper_words = [
            TimedWord("stream", 0.1, 0.4),
            TimedWord("ovate", 0.4, 0.7),
            TimedWord("ai", 0.8, 1.1),
        ]
        aligned = align_words_to_script(whisper_words, "StreamOvate AI!")
        self.assertEqual([w.word for w in aligned], ["StreamOvate", "AI!"])
        self.assertAlmostEqual(aligned[0].start_s, 0.1, places=3)
        self.assertAlmostEqual(aligned[0].end_s, 0.7, places=3)
        self.assertAlmostEqual(aligned[1].start_s, 0.8, places=3)
        self.assertAlmostEqual(aligned[1].end_s, 1.1, places=3)

        # Missed script word gets interpolated evenly between neighbors
        whisper_missed = [
            TimedWord("hello", 0.0, 0.3),
            TimedWord("world", 0.9, 1.2),
        ]
        aligned_missed = align_words_to_script(whisper_missed, "Hello amazing world")
        self.assertEqual([w.word for w in aligned_missed], ["Hello", "amazing", "world"])
        self.assertAlmostEqual(aligned_missed[1].start_s, 0.3, places=3)
        self.assertAlmostEqual(aligned_missed[1].end_s, 0.9, places=3)
        self.assertAlmostEqual(aligned_missed[2].start_s, 0.9, places=3)
        self.assertAlmostEqual(aligned_missed[2].end_s, 1.2, places=3)

        # Monotonic non-negative check
        prev_end = 0.0
        for w in aligned_missed:
            self.assertGreaterEqual(w.start_s, prev_end)
            self.assertGreaterEqual(w.end_s, w.start_s)
            prev_end = w.end_s

    def test_whisper_transcriber_lazy_load(self):
        wt = WhisperTranscriber()
        self.assertIsNone(wt._model)

    @staticmethod
    def _parse_ass_dialogues_cs(ass_content: str):
        dialogues = []
        pattern = re.compile(r"^Dialogue:\s*\d+,(\d+):(\d{2}):(\d{2})\.(\d{2}),(\d+):(\d{2}):(\d{2})\.(\d{2}),[^,]*,[^,]*,\d+,\d+,\d+,[^,]*,(.*)$")
        for line in ass_content.splitlines():
            if not line.startswith("Dialogue:"):
                continue
            m = pattern.match(line)
            assert m is not None, f"Failed to parse ASS line: {line}"
            sh, sm, ss, scs, eh, em, es, ecs, text = m.groups()
            start_cs = (int(sh) * 3600 + int(sm) * 60 + int(ss)) * 100 + int(scs)
            end_cs = (int(eh) * 3600 + int(em) * 60 + int(es)) * 100 + int(ecs)
            dialogues.append((start_cs, end_cs, text))
        return dialogues

    @staticmethod
    def _parse_srt_cues_ms(srt_content: str):
        cues = []
        pattern = re.compile(r"(\d{2}):(\d{2}):(\d{2}),(\d{3})\s*-->\s*(\d{2}):(\d{2}):(\d{2}),(\d{3})")
        for block in srt_content.strip().split("\n\n"):
            lines = [l.strip() for l in block.splitlines() if l.strip()]
            if len(lines) < 3:
                continue
            m = pattern.match(lines[1])
            assert m is not None, f"Failed to parse SRT timing: {lines[1]}"
            sh, sm, ss, sms, eh, em, es, ems = m.groups()
            start_ms = (int(sh) * 3600 + int(sm) * 60 + int(ss)) * 1000 + int(sms)
            end_ms = (int(eh) * 3600 + int(em) * 60 + int(es)) * 1000 + int(ems)
            cues.append((start_ms, end_ms, " ".join(lines[2:])))
        return cues

    def test_ass_zero_overlap_for_identical_and_tight_timestamps(self):
        # Reproduces the exact 5.36 overlap scenario plus trailing zero-duration words
        # and an ultra-cramped chunk (< 1 cs per word) plus a 0-cs collapsed chunk.
        chunks = [
            SubtitleChunk(
                chunk_index=1,
                scene_id=1,
                words=[
                    TimedWord("just", 5.36, 5.36),
                    TimedWord("do", 5.36, 5.36),
                    TimedWord("the", 5.36, 5.36),
                    TimedWord("thing", 5.37, 5.60),
                ],
                start_s=5.36,
                end_s=5.60,
                text="just do the thing",
            ),
            # Trailing zero-duration words at chunk end
            SubtitleChunk(
                chunk_index=2,
                scene_id=1,
                words=[
                    TimedWord("and", 5.60, 5.80),
                    TimedWord("stop", 5.90, 5.90),
                    TimedWord("now", 5.90, 5.90),
                ],
                start_s=5.60,
                end_s=5.90,
                text="and stop now",
            ),
            # Cramped chunk: 3 words inside 2 centiseconds
            SubtitleChunk(
                chunk_index=3,
                scene_id=2,
                words=[
                    TimedWord("alpha", 5.90, 5.90),
                    TimedWord("beta", 5.90, 5.90),
                    TimedWord("gamma", 5.90, 5.92),
                ],
                start_s=5.90,
                end_s=5.92,
                text="alpha beta gamma",
            ),
            # Completely collapsed 0-duration chunk
            SubtitleChunk(
                chunk_index=4,
                scene_id=2,
                words=[
                    TimedWord("ghost", 5.92, 5.92),
                    TimedWord("word", 5.92, 5.92),
                ],
                start_s=5.92,
                end_s=5.92,
                text="ghost word",
            ),
            # Normal chunk after collapsed chunk
            SubtitleChunk(
                chunk_index=5,
                scene_id=3,
                words=[
                    TimedWord("clean", 6.00, 6.20),
                    TimedWord("finish", 6.20, 6.50),
                ],
                start_s=6.00,
                end_s=6.50,
                text="clean finish",
            ),
        ]

        ass = generate_ass_content(chunks)
        dialogues = self._parse_ass_dialogues_cs(ass)
        self.assertGreater(len(dialogues), 0)

        # Every Dialogue must have positive duration and never overlap the previous one
        for idx, (start_cs, end_cs, _text) in enumerate(dialogues):
            self.assertLess(start_cs, end_cs, f"Non-positive ASS line at index {idx}: {start_cs}->{end_cs}")
            if idx > 0:
                prev_end_cs = dialogues[idx - 1][1]
                self.assertLessEqual(
                    prev_end_cs,
                    start_cs,
                    f"ASS overlap between line {idx - 1} (end={prev_end_cs}) and line {idx} (start={start_cs})",
                )

        # Chunk 1 has 24 cs for 4 words -> all 4 words get highlights without overlap
        chunk1_lines = [d for d in dialogues if "just" in d[2] and "thing" in d[2]]
        self.assertEqual(len(chunk1_lines), 4)
        self.assertEqual(chunk1_lines[0][0], 536)
        self.assertEqual(chunk1_lines[-1][1], 560)

        # Chunk 3 has only 2 cs for 3 words -> emits 2 non-overlapping 1-cs lines
        chunk3_lines = [d for d in dialogues if "alpha" in d[2] and "gamma" in d[2]]
        self.assertEqual(len(chunk3_lines), 2)
        self.assertEqual(chunk3_lines[0][:2], (590, 591))
        self.assertEqual(chunk3_lines[1][:2], (591, 592))

        # Verify SRT output also has zero overlap and omits the 0-duration chunk
        srt = generate_srt_content(chunks)
        cues = self._parse_srt_cues_ms(srt)
        self.assertEqual(len(cues), 4)
        for idx, (start_ms, end_ms, _text) in enumerate(cues):
            self.assertLess(start_ms, end_ms)
            if idx > 0:
                self.assertLessEqual(cues[idx - 1][1], start_ms)

    def test_srt_trims_overlapping_consecutive_cues(self):
        chunks = [
            SubtitleChunk(1, 1, [TimedWord("First", 0.0, 1.2)], 0.0, 1.2, "First"),
            SubtitleChunk(2, 1, [TimedWord("Second", 1.0, 1.5)], 1.0, 1.5, "Second"),
            SubtitleChunk(3, 1, [TimedWord("Zero", 1.5, 1.5)], 1.5, 1.5, "Zero"),
            SubtitleChunk(4, 2, [TimedWord("Third", 1.5, 2.0)], 1.5, 2.0, "Third"),
        ]
        srt = generate_srt_content(chunks)
        cues = self._parse_srt_cues_ms(srt)
        self.assertEqual(len(cues), 3)
        self.assertEqual(cues[0][:2], (0, 1000))
        self.assertEqual(cues[1][:2], (1000, 1500))
        self.assertEqual(cues[2][:2], (1500, 2000))

    def test_timestamp_carry_over_and_monotonic_clamp(self):
        self.assertEqual(format_ass_timestamp(59.996), "0:01:00.00")
        self.assertEqual(format_srt_timestamp(59.9996), "00:01:00,000")

        words = [
            TimedWord("one", 1.0, 1.4),
            TimedWord("two", 1.2, 1.3),
            TimedWord("three", 1.5, 2.5),
        ]
        clamped = clamp_words_to_scene(words, 1.0, 2.0)
        self.assertEqual(clamped[0].start_s, 1.0)
        self.assertEqual(clamped[0].end_s, 1.4)
        self.assertEqual(clamped[1].start_s, 1.4)
        self.assertEqual(clamped[1].end_s, 1.4)
        self.assertEqual(clamped[2].start_s, 1.5)
        self.assertEqual(clamped[2].end_s, 2.0)

        self.assertEqual(tokenize_script("  Hello\tworld\n\nagain!  "), ["Hello", "world", "again!"])


if __name__ == "__main__":
    unittest.main()
