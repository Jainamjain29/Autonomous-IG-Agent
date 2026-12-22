"""Subtitle generation, word-level timing, chunking, and SRT/ASS builders."""
from __future__ import annotations

import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Union


@dataclass
class TimedWord:
    """Individual word with exact speech timestamps."""
    word: str
    start_s: float
    end_s: float

    def to_dict(self) -> Dict[str, Any]:
        return {
            "word": self.word,
            "start_s": round(self.start_s, 3),
            "end_s": round(self.end_s, 3),
        }


@dataclass
class SubtitleChunk:
    """A subtitle chunk of 2-4 words within a single scene."""
    chunk_index: int
    scene_id: Any
    words: List[TimedWord]
    start_s: float
    end_s: float
    text: str


def format_srt_timestamp(seconds: float) -> str:
    """Convert timestamp in seconds to standard SRT format HH:MM:SS,mmm."""
    if seconds < 0:
        seconds = 0.0
    hours = int(seconds // 3600)
    minutes = int((seconds % 3600) // 60)
    secs = int(seconds % 60)
    millis = int(round((seconds - int(seconds)) * 1000))
    if millis >= 1000:
        millis = 999
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"


def format_ass_timestamp(seconds: float) -> str:
    """Convert timestamp in seconds to standard ASS format H:MM:SS.cc."""
    if seconds < 0:
        seconds = 0.0
    hours = int(seconds // 3600)
    minutes = int((seconds % 3600) // 60)
    secs = int(seconds % 60)
    centis = int(round((seconds - int(seconds)) * 100))
    if centis >= 100:
        centis = 99
    return f"{hours}:{minutes:02d}:{secs:02d}.{centis:02d}"


def clamp_words_to_scene(
    words: List[TimedWord],
    scene_start_s: float,
    scene_end_s: float,
) -> List[TimedWord]:
    """Clamp word timestamps strictly inside their scene window."""
    clamped: List[TimedWord] = []
    for w in words:
        s = max(scene_start_s, min(w.start_s, scene_end_s))
        e = max(s, min(w.end_s, scene_end_s))
        clamped.append(TimedWord(word=w.word, start_s=round(s, 3), end_s=round(e, 3)))
    return clamped


def chunk_scene_words(
    words: List[TimedWord],
    scene_id: Any,
    start_chunk_idx: int = 1,
) -> List[SubtitleChunk]:
    """Break a scene's timed words into 2-4 word chunks.
    
    Rules:
    - 2-4 words per chunk.
    - Break at sentence end punctuation (. ! ? ; :) if chunk has >= 2 words.
    - Break at pauses > 0.35s between words if chunk has >= 2 words.
    - Never span across scenes.
    """
    if not words:
        return []

    chunks_words: List[List[TimedWord]] = []
    curr_chunk: List[TimedWord] = []

    sentence_end_chars = {".", "!", "?", ";", ":"}

    for i, w in enumerate(words):
        curr_chunk.append(w)
        is_last_word = (i == len(words) - 1)

        if is_last_word:
            chunks_words.append(curr_chunk)
            break

        next_w = words[i + 1]
        pause_to_next = max(0.0, next_w.start_s - w.end_s)
        has_punct = any(w.word.strip().endswith(p) for p in sentence_end_chars)

        # Break conditions:
        # 1. 4 words maximum reached
        if len(curr_chunk) >= 4:
            chunks_words.append(curr_chunk)
            curr_chunk = []
        # 2. Sentence end punctuation and chunk has at least 2 words
        elif len(curr_chunk) >= 2 and has_punct:
            chunks_words.append(curr_chunk)
            curr_chunk = []
        # 3. Speech pause > 0.35s and chunk has at least 2 words
        elif len(curr_chunk) >= 2 and pause_to_next > 0.35:
            chunks_words.append(curr_chunk)
            curr_chunk = []

    # If the last chunk ended with only 1 word and previous chunk has space, merge it
    if len(chunks_words) > 1 and len(chunks_words[-1]) == 1 and len(chunks_words[-2]) < 4:
        last_single = chunks_words.pop()
        chunks_words[-1].extend(last_single)

    result: List[SubtitleChunk] = []
    idx = start_chunk_idx
    for cw in chunks_words:
        if not cw:
            continue
        c_start = min(w.start_s for w in cw)
        c_end = max(w.end_s for w in cw)
        text = " ".join(w.word for w in cw)
        result.append(
            SubtitleChunk(
                chunk_index=idx,
                scene_id=scene_id,
                words=cw,
                start_s=round(c_start, 3),
                end_s=round(c_end, 3),
                text=text,
            )
        )
        idx += 1

    return result


def generate_srt_content(chunks: List[SubtitleChunk]) -> str:
    """Generate standard SubRip (SRT) format text from chunks."""
    if not chunks:
        return ""

    blocks = []
    for c in chunks:
        clean_text = c.text.strip()
        if not clean_text:
            continue
        start_ts = format_srt_timestamp(c.start_s)
        end_ts = format_srt_timestamp(c.end_s)
        blocks.append(f"{c.chunk_index}\n{start_ts} --> {end_ts}\n{clean_text}\n")

    return "\n".join(blocks).strip() + "\n" if blocks else ""


def generate_ass_content(chunks: List[SubtitleChunk]) -> str:
    """Generate Advanced SubStation Alpha (ASS) format with word-highlight tags."""
    if not chunks:
        return ""

    header = """[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Arial,52,&H00FFFFFF,&H000000FF,&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,3,2,2,60,60,180,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""

    dialogue_lines = []
    for c in chunks:
        words = c.words
        num_words = len(words)
        for k, curr_w in enumerate(words):
            # Display window for word k highlight
            start_t = curr_w.start_s
            if k < num_words - 1:
                end_t = max(start_t + 0.05, words[k + 1].start_s)
            else:
                end_t = max(start_t + 0.05, c.end_s)

            # Build line with current word highlighted (Yellow: &H00FFFF&, White: &HFFFFFF&)
            parts = []
            for j, w in enumerate(words):
                if j == k:
                    parts.append(r"{\c&H00FFFF&}" + w.word + r"{\c&HFFFFFF&}")
                else:
                    parts.append(w.word)

            line_text = " ".join(parts)
            start_str = format_ass_timestamp(start_t)
            end_str = format_ass_timestamp(end_t)
            dialogue_lines.append(
                f"Dialogue: 0,{start_str},{end_str},Default,,0,0,0,,{line_text}"
            )

    return header + "\n".join(dialogue_lines) + "\n"


class TranscriberProvider(ABC):
    """Abstract interface for speech transcription and word timestamp extraction."""

    @abstractmethod
    def transcribe_words(
        self,
        audio_path: Union[str, Path],
        prompt_text: Optional[str] = None,
    ) -> List[TimedWord]:
        """Transcribe speech in an audio file and return word-level timestamps."""
        raise NotImplementedError


class WhisperTranscriber(TranscriberProvider):
    """Production transcriber using OpenAI Whisper locally with word timestamps."""

    def __init__(self, model_name: str = "base"):
        self.model_name = model_name
        self._model = None

    def _get_model(self):
        if self._model is None:
            import whisper
            self._model = whisper.load_model(self.model_name)
        return self._model

    def transcribe_words(
        self,
        audio_path: Union[str, Path],
        prompt_text: Optional[str] = None,
    ) -> List[TimedWord]:
        model = self._get_model()
        transcribe_kwargs: Dict[str, Any] = {"word_timestamps": True}
        if prompt_text:
            transcribe_kwargs["initial_prompt"] = prompt_text

        raw = model.transcribe(str(audio_path), **transcribe_kwargs)
        words: List[TimedWord] = []

        for seg in raw.get("segments", []):
            for w in seg.get("words", []):
                word_str = str(w.get("word", "")).strip()
                if word_str:
                    words.append(
                        TimedWord(
                            word=word_str,
                            start_s=float(w.get("start", 0.0)),
                            end_s=float(w.get("end", 0.0)),
                        )
                    )

        # Fallback if no word-level timestamps returned by model
        if not words and raw.get("segments"):
            for seg in raw["segments"]:
                seg_words = seg.get("text", "").strip().split()
                if not seg_words:
                    continue
                seg_s = float(seg.get("start", 0.0))
                seg_e = float(seg.get("end", seg_s + 1.0))
                dur_per = (seg_e - seg_s) / len(seg_words)
                for i, sw in enumerate(seg_words):
                    words.append(
                        TimedWord(
                            word=sw,
                            start_s=round(seg_s + i * dur_per, 3),
                            end_s=round(seg_s + (i + 1) * dur_per, 3),
                        )
                    )

        return words


class FakeTranscriber(TranscriberProvider):
    """Deterministic offline transcriber for testing without Whisper or AppLocker blocks."""

    def __init__(self, scripted_words: Optional[List[TimedWord]] = None):
        self.scripted_words = scripted_words
        self.call_history: List[dict] = []

    def transcribe_words(
        self,
        audio_path: Union[str, Path],
        prompt_text: Optional[str] = None,
    ) -> List[TimedWord]:
        self.call_history.append({"audio_path": str(audio_path), "prompt_text": prompt_text})

        if self.scripted_words is not None:
            return self.scripted_words

        text = prompt_text or "Hello world this is a test narration for the automated video pipeline."
        words = text.strip().split()
        if not words:
            return []

        # Synthetic pacing: 0.35s per word with 0.05s pause
        result: List[TimedWord] = []
        t = 0.0
        for w in words:
            result.append(TimedWord(word=w, start_s=round(t, 3), end_s=round(t + 0.35, 3)))
            t += 0.40

        return result
