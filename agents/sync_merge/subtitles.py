"""Subtitle generation, word-level timing, chunking, and SRT/ASS builders."""
from __future__ import annotations

import difflib
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union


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


def _to_milliseconds(seconds: float) -> int:
    """Convert seconds to non-negative rounded SRT milliseconds."""
    if seconds < 0:
        return 0
    return int(round(seconds * 1000))


def _to_centiseconds(seconds: float) -> int:
    """Convert seconds to non-negative rounded ASS centiseconds."""
    if seconds < 0:
        return 0
    return int(round(seconds * 100))


def _format_srt_ms(total_ms: int) -> str:
    """Format integer milliseconds as standard SRT HH:MM:SS,mmm."""
    total_ms = max(0, int(total_ms))
    hours, rem = divmod(total_ms, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    secs, millis = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"


def _format_ass_cs(total_cs: int) -> str:
    """Format integer centiseconds as standard ASS H:MM:SS.cc."""
    total_cs = max(0, int(total_cs))
    hours, rem = divmod(total_cs, 360_000)
    minutes, rem = divmod(rem, 6_000)
    secs, centis = divmod(rem, 100)
    return f"{hours}:{minutes:02d}:{secs:02d}.{centis:02d}"


def format_srt_timestamp(seconds: float) -> str:
    """Convert timestamp in seconds to standard SRT format HH:MM:SS,mmm."""
    return _format_srt_ms(_to_milliseconds(seconds))


def format_ass_timestamp(seconds: float) -> str:
    """Convert timestamp in seconds to standard ASS format H:MM:SS.cc."""
    return _format_ass_cs(_to_centiseconds(seconds))


def tokenize_script(text: str) -> List[str]:
    """Tokenize script text into ordered non-whitespace words."""
    return re.findall(r"\S+", text or "")


def clamp_words_to_scene(
    words: List[TimedWord],
    scene_start_s: float,
    scene_end_s: float,
) -> List[TimedWord]:
    """Clamp word timestamps strictly inside their scene window in monotonic order."""
    clamped: List[TimedWord] = []
    win_start = float(scene_start_s)
    win_end = max(win_start, float(scene_end_s))
    prev_end = win_start
    for w in words:
        s = max(win_start, prev_end, min(float(w.start_s), win_end))
        e = max(s, min(float(w.end_s), win_end))
        s_r = round(s, 3)
        e_r = round(e, 3)
        if s_r < win_start:
            s_r = win_start
        if s_r > win_end:
            s_r = win_end
        if e_r < s_r:
            e_r = s_r
        if e_r > win_end:
            e_r = win_end
        clamped.append(TimedWord(word=w.word, start_s=s_r, end_s=e_r))
        prev_end = e_r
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


def _normalize_token(token: str) -> str:
    """Normalize token for fuzzy matching: lowercase, alphanumeric only."""
    return re.sub(r"[^a-z0-9]", "", token.lower())


def _distribute_span_proportionally(
    tokens: List[str],
    span_start_s: float,
    span_end_s: float,
) -> List[TimedWord]:
    """Distribute [span_start_s, span_end_s] proportionally across script tokens."""
    if not tokens:
        return []
    start = max(0.0, float(span_start_s))
    end = max(start, float(span_end_s))
    if len(tokens) == 1:
        return [TimedWord(word=tokens[0], start_s=round(start, 3), end_s=round(end, 3))]

    weights = [max(1, len(_normalize_token(t)) or len(t)) for t in tokens]
    total_w = float(sum(weights))
    total_dur = end - start

    result: List[TimedWord] = []
    cursor = start
    for i, (tok, w) in enumerate(zip(tokens, weights)):
        if i == len(tokens) - 1:
            tok_end = end
        else:
            tok_end = cursor + total_dur * (w / total_w)
        result.append(TimedWord(word=tok, start_s=round(cursor, 3), end_s=round(tok_end, 3)))
        cursor = tok_end
    return result


def align_words_to_script(
    whisper_words: List[TimedWord],
    script_text: str,
) -> List[TimedWord]:
    """Align Whisper word timestamps to exact script text using difflib.SequenceMatcher.

    Always returns every script word in exact script order with original casing and
    punctuation, using Whisper timing only, with monotonic non-negative timestamps.
    """
    script_tokens = tokenize_script(script_text)
    if not script_tokens:
        return list(whisper_words)

    if not whisper_words:
        # No Whisper timings available: return monotonic non-negative placeholders
        return [
            TimedWord(word=tok, start_s=0.0, end_s=0.0)
            for tok in script_tokens
        ]

    script_norm = [_normalize_token(tok) for tok in script_tokens]
    whisper_norm = [_normalize_token(w.word) for w in whisper_words]

    matcher = difflib.SequenceMatcher(None, script_norm, whisper_norm, autojunk=False)
    aligned: List[Optional[TimedWord]] = [None] * len(script_tokens)

    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            for offset in range(i2 - i1):
                ww = whisper_words[j1 + offset]
                aligned[i1 + offset] = TimedWord(
                    word=script_tokens[i1 + offset],
                    start_s=float(ww.start_s),
                    end_s=float(ww.end_s),
                )
        elif tag == "replace":
            w_start = float(whisper_words[j1].start_s)
            w_end = float(whisper_words[j2 - 1].end_s)
            span_words = _distribute_span_proportionally(
                script_tokens[i1:i2], w_start, w_end
            )
            for offset, tw in enumerate(span_words):
                aligned[i1 + offset] = tw
        # tag == "insert": extra Whisper words ignored (script text is canonical)
        # tag == "delete": missed script words left as None for gap interpolation

    # Pass 2: interpolate missed script words evenly between neighboring anchors
    n = len(script_tokens)
    idx = 0
    while idx < n:
        if aligned[idx] is not None:
            idx += 1
            continue
        run_start = idx
        while idx < n and aligned[idx] is None:
            idx += 1
        run_end = idx
        count = run_end - run_start

        if run_start > 0 and aligned[run_start - 1] is not None:
            gap_start = aligned[run_start - 1].end_s
        else:
            gap_start = 0.0

        if run_end < n and aligned[run_end] is not None:
            gap_end = aligned[run_end].start_s
        else:
            gap_end = max(gap_start, float(whisper_words[-1].end_s))

        gap_start = max(0.0, gap_start)
        gap_end = max(gap_start, gap_end)
        step = (gap_end - gap_start) / count if count > 0 else 0.0

        for k in range(count):
            s = gap_start + k * step
            e = gap_end if k == count - 1 else gap_start + (k + 1) * step
            aligned[run_start + k] = TimedWord(
                word=script_tokens[run_start + k],
                start_s=s,
                end_s=e,
            )

    # Pass 3: enforce monotonic non-negative timestamps
    result: List[TimedWord] = []
    last_end = 0.0
    for item in aligned:
        assert item is not None
        s = max(0.0, last_end, float(item.start_s))
        e = max(s, float(item.end_s))
        result.append(TimedWord(word=item.word, start_s=round(s, 3), end_s=round(e, 3)))
        last_end = round(e, 3)

    return result


def hold_chunk_gaps(
    chunks: List[SubtitleChunk],
    scene_timings: List[Dict[str, Any]],
    max_gap_s: float = 1.0,
) -> List[SubtitleChunk]:
    """Hold subtitle cues across short intra-scene gaps and to scene end.

    Rules:
    - Group/order chunks per scene_id.
    - Consecutive chunks in the same scene: if 0 < (next.start_s - curr.end_s) < max_gap_s,
      extend curr.end_s = next.start_s.
    - Last chunk of each scene: extend last.end_s to scene's end_s if scene_end > last.end_s.
    - Never allow curr.end_s to overlap next.start_s or exceed scene_end.
    """
    if not chunks:
        return []

    scene_end_map: Dict[Any, float] = {}
    scene_order: List[Any] = []
    for st in scene_timings or []:
        if "scene_id" not in st:
            continue
        sid = st["scene_id"]
        if sid not in scene_order:
            scene_order.append(sid)
        if st.get("end_s") is not None:
            scene_end_map[sid] = float(st["end_s"])

    grouped: Dict[Any, List[SubtitleChunk]] = {}
    for c in chunks:
        sid = c.scene_id
        if sid not in grouped:
            grouped[sid] = []
            if sid not in scene_order:
                scene_order.append(sid)
        grouped[sid].append(c)

    result: List[SubtitleChunk] = []
    next_idx = 1

    for sid in scene_order:
        scene_chunks = grouped.get(sid)
        if not scene_chunks:
            continue

        ordered = sorted(scene_chunks, key=lambda c: (c.start_s, c.chunk_index))
        scene_end = scene_end_map.get(sid)
        if scene_end is None:
            scene_end = scene_end_map.get(str(sid))

        for i, c in enumerate(ordered):
            new_start = round(float(c.start_s), 3)
            new_end = float(c.end_s)

            if i < len(ordered) - 1:
                nxt = ordered[i + 1]
                nxt_start = float(nxt.start_s)
                gap = nxt_start - new_end
                if 0.0 < gap < max_gap_s:
                    new_end = nxt_start
                # Never overlap next chunk
                if new_end > nxt_start:
                    new_end = nxt_start
            else:
                # Last chunk of the scene: hold until scene end_s
                if scene_end is not None and scene_end > new_end:
                    new_end = scene_end

            # Never exceed scene_end
            if scene_end is not None and new_end > scene_end:
                new_end = scene_end

            new_end = round(max(new_start, new_end), 3)

            result.append(
                SubtitleChunk(
                    chunk_index=c.chunk_index if c.chunk_index else next_idx,
                    scene_id=c.scene_id,
                    words=list(c.words),
                    start_s=new_start,
                    end_s=new_end,
                    text=c.text,
                )
            )
            next_idx += 1

    return result


def _estimate_text_width_px(text: str, font_size: int = 72) -> float:
    """Rough pixel width estimate for Arial Bold text to avoid >2 line ASS wrapping."""
    total = 0.0
    for ch in text:
        if ch in " ilI1.,:;'!|":
            total += 0.28 * font_size
        elif ch in "MWmw@%":
            total += 0.78 * font_size
        elif ch.isupper():
            total += 0.64 * font_size
        else:
            total += 0.52 * font_size
    return total


def _find_two_line_split(
    words: List[str],
    font_size: int = 72,
    max_line_px: float = 895.0,
) -> Optional[int]:
    """Return word split index for max 2 balanced lines if text exceeds max_line_px."""
    if len(words) < 2:
        return None
    full_line = " ".join(words)
    if _estimate_text_width_px(full_line, font_size=font_size) <= max_line_px:
        return None

    mid = len(words) / 2.0
    best_idx = 1
    best_score: Optional[Tuple[float, float]] = None

    for idx in range(1, len(words)):
        left_w = _estimate_text_width_px(" ".join(words[:idx]), font_size=font_size)
        right_w = _estimate_text_width_px(" ".join(words[idx:]), font_size=font_size)
        score = (max(left_w, right_w), abs(idx - mid))
        if best_score is None or score < best_score:
            best_score = score
            best_idx = idx

    return best_idx


def _allocate_ass_word_windows_cs(
    words: List[TimedWord],
    chunk_start_cs: int,
    chunk_end_cs: int,
) -> List[Tuple[int, int, int]]:
    """Compute non-overlapping (word_idx, start_cs, end_cs) highlight windows.

    Every returned tuple satisfies start_cs < end_cs and prev_end_cs <= next_start_cs
    within [chunk_start_cs, chunk_end_cs]. Zero-duration highlights are redistributed
    across neighboring slack inside the chunk; if the chunk is shorter in centiseconds
    than its word count, un-renderable 0-cs highlights are dropped while keeping the
    full chunk text visible on active lines.
    """
    n = len(words)
    available_cs = chunk_end_cs - chunk_start_cs
    if n == 0 or available_cs <= 0:
        return []

    raw_starts = [
        max(chunk_start_cs, min(_to_centiseconds(w.start_s), chunk_end_cs))
        for w in words
    ]
    raw_starts[0] = chunk_start_cs
    for k in range(1, n):
        if raw_starts[k] < raw_starts[k - 1]:
            raw_starts[k] = raw_starts[k - 1]

    durs = [
        (raw_starts[k + 1] - raw_starts[k]) if k < n - 1 else (chunk_end_cs - raw_starts[k])
        for k in range(n)
    ]

    if available_cs < n:
        keep = [i for i, d in enumerate(durs) if d > 0]
        if len(keep) < available_cs:
            for i in range(n):
                if i not in keep:
                    keep.append(i)
                    if len(keep) == available_cs:
                        break
        kept_indices = sorted(keep[:available_cs])
        alloc = [1] * len(kept_indices)
        extra = available_cs - len(kept_indices)
        if extra > 0:
            for pos, idx in enumerate(kept_indices):
                add = min(extra, max(0, durs[idx] - 1))
                alloc[pos] += add
                extra -= add
            if extra > 0:
                alloc[-1] += extra
        result: List[Tuple[int, int, int]] = []
        cursor = chunk_start_cs
        for word_idx, dur in zip(kept_indices, alloc):
            result.append((word_idx, cursor, cursor + dur))
            cursor += dur
        return result

    # Pass 1: split contiguous runs of 0-cs words evenly with an adjacent word
    # that has enough duration to give every word in the cluster at least 1 cs.
    idx = 0
    while idx < n:
        if durs[idx] > 0:
            idx += 1
            continue
        run_start = idx
        while idx < n and durs[idx] == 0:
            idx += 1
        run_end = idx
        run_len = run_end - run_start

        if run_end < n and durs[run_end] >= run_len + 1:
            total = durs[run_end]
            cluster_len = run_len + 1
            base, rem = divmod(total, cluster_len)
            for offset in range(cluster_len):
                durs[run_start + offset] = base + (1 if offset < rem else 0)
        elif run_start > 0 and durs[run_start - 1] >= run_len + 1:
            total = durs[run_start - 1]
            cluster_len = run_len + 1
            base, rem = divmod(total, cluster_len)
            for offset in range(cluster_len):
                durs[run_start - 1 + offset] = base + (1 if offset < rem else 0)

    # Pass 2: borrow 1 cs from the nearest donor (>= 2 cs) for any remaining 0-cs word.
    # Terminates because sum(durs) == available_cs >= n.
    for k in range(n):
        if durs[k] > 0:
            continue
        donor = min(
            (j for j in range(n) if durs[j] >= 2),
            key=lambda j: (abs(j - k), -durs[j]),
        )
        durs[donor] -= 1
        durs[k] += 1

    result = []
    cursor = chunk_start_cs
    for k, dur in enumerate(durs):
        result.append((k, cursor, cursor + dur))
        cursor += dur
    return result


def generate_srt_content(chunks: List[SubtitleChunk]) -> str:
    """Generate standard SubRip (SRT) format text from chunks without overlaps."""
    if not chunks:
        return ""

    valid_chunks = [c for c in chunks if c.text.strip()]
    if not valid_chunks:
        return ""

    ordered = sorted(
        valid_chunks,
        key=lambda c: (_to_milliseconds(c.start_s), _to_milliseconds(c.end_s), c.chunk_index),
    )

    blocks = []
    prev_end_ms = 0
    cue_num = 1
    for i, c in enumerate(ordered):
        clean_text = c.text.strip()
        start_ms = max(prev_end_ms, _to_milliseconds(c.start_s))
        end_ms = _to_milliseconds(c.end_s)
        if i < len(ordered) - 1:
            next_start_ms = _to_milliseconds(ordered[i + 1].start_s)
            if end_ms > next_start_ms:
                end_ms = next_start_ms
        if start_ms >= end_ms:
            continue
        start_ts = _format_srt_ms(start_ms)
        end_ts = _format_srt_ms(end_ms)
        blocks.append(f"{cue_num}\n{start_ts} --> {end_ts}\n{clean_text}\n")
        prev_end_ms = end_ms
        cue_num += 1

    return "\n".join(blocks).strip() + "\n" if blocks else ""


def generate_ass_content(chunks: List[SubtitleChunk]) -> str:
    """Generate Advanced SubStation Alpha (ASS) format with word-highlight tags."""
    if not chunks:
        return ""

    header = """[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
WrapStyle: 0
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Arial,72,&H00FFFFFF,&H000000FF,&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,5,2,2,65,120,680,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""

    valid_chunks = [c for c in chunks if c.words]
    ordered_chunks = sorted(
        valid_chunks,
        key=lambda c: (_to_centiseconds(c.start_s), _to_centiseconds(c.end_s), c.chunk_index),
    )

    dialogue_lines = []
    prev_end_cs = 0
    for i, c in enumerate(ordered_chunks):
        words = c.words
        plain_words = [
            w.word.replace("\r", " ").replace("\n", " ").replace(r"\N", " ").strip()
            for w in words
        ]
        split_idx = _find_two_line_split(plain_words, font_size=72, max_line_px=895.0)

        c_start_cs = max(prev_end_cs, _to_centiseconds(c.start_s))
        c_end_cs = _to_centiseconds(c.end_s)
        if i < len(ordered_chunks) - 1:
            next_start_cs = _to_centiseconds(ordered_chunks[i + 1].start_s)
            if c_end_cs > next_start_cs:
                c_end_cs = next_start_cs

        windows = _allocate_ass_word_windows_cs(words, c_start_cs, c_end_cs)
        if not windows:
            continue

        for k, start_cs, end_cs in windows:
            # Build line with current word highlighted (Yellow: &H00FFFF&, White: &HFFFFFF&)
            parts = []
            for j, word_text in enumerate(plain_words):
                if j == k:
                    parts.append(r"{\c&H00FFFF&}" + word_text + r"{\c&HFFFFFF&}")
                else:
                    parts.append(word_text)

            if split_idx is not None:
                line_text = " ".join(parts[:split_idx]) + r"\N" + " ".join(parts[split_idx:])
            else:
                line_text = " ".join(parts)

            start_str = _format_ass_cs(start_cs)
            end_str = _format_ass_cs(end_cs)
            dialogue_lines.append(
                f"Dialogue: 0,{start_str},{end_str},Default,,0,0,0,,{line_text}"
            )

        prev_end_cs = windows[-1][2]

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
