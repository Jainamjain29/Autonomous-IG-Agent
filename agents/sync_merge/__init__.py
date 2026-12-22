"""Sync Merge Agent package."""
from agents.sync_merge.agent import SyncMergeAgent
from agents.sync_merge.alignment import calculate_cumulative_scene_timings
from agents.sync_merge.merger import VideoMerger
from agents.sync_merge.subtitles import (
    FakeTranscriber,
    SubtitleChunk,
    TimedWord,
    TranscriberProvider,
    WhisperTranscriber,
    clamp_words_to_scene,
    chunk_scene_words,
    format_ass_timestamp,
    format_srt_timestamp,
    generate_ass_content,
    generate_srt_content,
)
from agents.sync_merge.tts import (
    EdgeTTSProvider,
    FakeTTSProvider,
    TTSProvider,
    concatenate_audio_files,
    generate_silence_audio,
)

__all__ = [
    "SyncMergeAgent",
    "TTSProvider",
    "EdgeTTSProvider",
    "FakeTTSProvider",
    "TranscriberProvider",
    "WhisperTranscriber",
    "FakeTranscriber",
    "TimedWord",
    "SubtitleChunk",
    "VideoMerger",
    "format_srt_timestamp",
    "format_ass_timestamp",
    "generate_srt_content",
    "generate_ass_content",
    "clamp_words_to_scene",
    "chunk_scene_words",
    "calculate_cumulative_scene_timings",
    "generate_silence_audio",
    "concatenate_audio_files",
]
