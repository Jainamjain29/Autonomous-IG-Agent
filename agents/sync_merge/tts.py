"""Text-to-Speech (TTS) providers for Sync & Merge Agent."""
from __future__ import annotations

import asyncio
import os
import subprocess
from abc import ABC, abstractmethod
from pathlib import Path
from typing import List, Optional, Union

import imageio_ffmpeg


class TTSProvider(ABC):
    """Abstract interface for speech synthesis providers."""

    @abstractmethod
    def generate_voiceover(
        self,
        text: str,
        output_path: Union[str, Path],
        voice: Optional[str] = None,
        rate: Optional[str] = None,
    ) -> Path:
        """Synthesize text to an audio file (e.g. mp3) and return the output Path."""
        raise NotImplementedError


def generate_silence_audio(
    duration_s: float,
    output_path: Union[str, Path],
    ffmpeg_exe: Optional[str] = None,
) -> Path:
    """Generate a valid silent MP3 file of exact duration using FFmpeg."""
    out = Path(output_path).resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    exe = ffmpeg_exe or imageio_ffmpeg.get_ffmpeg_exe()

    dur = max(0.05, round(float(duration_s), 3))
    cmd = [
        exe,
        "-y",
        "-f", "lavfi",
        "-i", "anullsrc=r=44100:cl=mono",
        "-t", f"{dur:.3f}",
        "-c:a", "libmp3lame",
        "-b:a", "192k",
        str(out),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"FFmpeg silence audio generation failed: {res.stderr}")
    return out


def concatenate_audio_files(
    audio_paths: List[Union[str, Path]],
    output_path: Union[str, Path],
    ffmpeg_exe: Optional[str] = None,
) -> Path:
    """Concatenate multiple audio files into a single audio file via FFmpeg concat demuxer."""
    out = Path(output_path).resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    exe = ffmpeg_exe or imageio_ffmpeg.get_ffmpeg_exe()

    if not audio_paths:
        raise ValueError("No audio paths provided to concatenate.")

    list_file = out.parent / "audio_concat_list.txt"
    with open(list_file, "w", encoding="utf-8") as f:
        for p in audio_paths:
            p_str = str(Path(p).resolve()).replace("\\", "/")
            f.write(f"file '{p_str}'\n")

    cmd = [
        exe,
        "-y",
        "-f", "concat",
        "-safe", "0",
        "-i", str(list_file).replace("\\", "/"),
        "-c:a", "libmp3lame",
        "-b:a", "192k",
        "-ar", "44100",
        str(out),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"FFmpeg audio concat failed: {res.stderr}")
    return out


class EdgeTTSProvider(TTSProvider):
    """Production TTS provider using Microsoft Edge TTS (edge_tts library / CLI)."""

    DEFAULT_VOICE = "en-IN-PrabhatNeural"

    def __init__(self, default_voice: Optional[str] = None):
        self.default_voice = default_voice or self.DEFAULT_VOICE

    def generate_voiceover(
        self,
        text: str,
        output_path: Union[str, Path],
        voice: Optional[str] = None,
        rate: Optional[str] = None,
    ) -> Path:
        out = Path(output_path).resolve()
        out.parent.mkdir(parents=True, exist_ok=True)
        selected_voice = voice or self.default_voice

        # Attempt in-process async generation via edge_tts Communicate
        try:
            import edge_tts

            async def _run():
                rate_arg = rate if rate else "+0%"
                communicate = edge_tts.Communicate(text=text, voice=selected_voice, rate=rate_arg)
                await communicate.save(str(out))

            # Run in existing or fresh asyncio loop
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None

            if loop and loop.is_running():
                import concurrent.futures
                with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                    pool.submit(asyncio.run, _run()).result()
            else:
                asyncio.run(_run())

        except Exception:
            # Fallback to edge-tts CLI tool if installed
            cmd = ["edge-tts", "--voice", selected_voice, "--text", text, "--write-media", str(out)]
            if rate:
                cmd.extend(["--rate", rate])
            subprocess.run(cmd, check=True)

        if not out.exists() or out.stat().st_size == 0:
            raise RuntimeError(f"EdgeTTS failed to generate audio at {out}")

        return out


class FakeTTSProvider(TTSProvider):
    """Deterministic offline TTS provider for testing without network or external APIs.
    
    Generates a valid audio file using FFmpeg tone / silent source.
    """

    DEFAULT_VOICE = "en-IN-PrabhatNeural"

    def __init__(
        self,
        fixed_duration_s: Optional[float] = None,
        words_per_second: float = 2.5,
        default_voice: Optional[str] = None,
    ):
        self.fixed_duration_s = fixed_duration_s
        self.words_per_second = words_per_second
        self.default_voice = default_voice or self.DEFAULT_VOICE
        self.call_history: List[dict] = []

    def generate_voiceover(
        self,
        text: str,
        output_path: Union[str, Path],
        voice: Optional[str] = None,
        rate: Optional[str] = None,
    ) -> Path:
        out = Path(output_path).resolve()
        out.parent.mkdir(parents=True, exist_ok=True)
        selected_voice = voice or self.default_voice

        self.call_history.append({
            "text": text,
            "output_path": str(out),
            "voice": selected_voice,
            "rate": rate,
        })

        if self.fixed_duration_s is not None:
            dur = max(0.2, float(self.fixed_duration_s))
        else:
            word_count = max(1, len(text.strip().split()))
            dur = max(0.5, round(word_count / self.words_per_second, 2))

        ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
        cmd = [
            ffmpeg_exe,
            "-y",
            "-f", "lavfi",
            "-i", "anullsrc=r=44100:cl=mono",
            "-t", f"{dur:.3f}",
            "-c:a", "libmp3lame",
            "-b:a", "192k",
            str(out),
        ]
        res = subprocess.run(cmd, capture_output=True, text=True)
        if res.returncode != 0:
            raise RuntimeError(f"FakeTTS FFmpeg generation failed: {res.stderr}")

        return out
