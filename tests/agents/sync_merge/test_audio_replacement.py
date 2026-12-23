"""Test verifying SyncMergeAgent completely replaces source clip audio with the voiceover track."""
from __future__ import annotations

import json
import math
import struct
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Optional, Union

import imageio_ffmpeg

from agents.sync_merge.agent import SyncMergeAgent
from agents.sync_merge.subtitles import FakeTranscriber
from agents.sync_merge.tts import FakeTTSProvider
from core.contracts import AgentTask, RunSpec
from core.runfolder import create_run

SAMPLE_RATE = 16000


def _make_tone_mp4(path: Path, freq_hz: float, duration_s: float = 2.0, ffmpeg_exe: str | None = None) -> Path:
    """Create a valid tiny MP4 video carrying a distinctive sine wave audio track."""
    exe = ffmpeg_exe or imageio_ffmpeg.get_ffmpeg_exe()
    path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        exe,
        "-y",
        "-f", "lavfi",
        "-i", f"color=c=navy:s=108x192:d={duration_s}",
        "-f", "lavfi",
        "-i", f"sine=frequency={freq_hz}:duration={duration_s}:sample_rate=44100",
        "-pix_fmt", "yuv420p",
        "-c:v", "libx264",
        "-r", "24",
        "-c:a", "aac",
        "-b:a", "128k",
        "-shortest",
        str(path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"FFmpeg failed to generate tone MP4: {res.stderr}")
    return path


def _make_tone_mp3(path: Path, freq_hz: float, duration_s: float = 2.0, ffmpeg_exe: str | None = None) -> Path:
    """Create a valid MP3 audio file carrying a pure sine wave tone."""
    exe = ffmpeg_exe or imageio_ffmpeg.get_ffmpeg_exe()
    path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        exe,
        "-y",
        "-f", "lavfi",
        "-i", f"sine=frequency={freq_hz}:duration={duration_s}:sample_rate=44100",
        "-c:a", "libmp3lame",
        "-b:a", "192k",
        str(path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"FFmpeg failed to generate tone MP3: {res.stderr}")
    return path


def _extract_mono_pcm_samples(media_path: Path, ffmpeg_exe: str, sample_rate: int = SAMPLE_RATE) -> list[float]:
    """Decode a media file's audio track to normalized mono float samples via FFmpeg pipe."""
    cmd = [
        ffmpeg_exe,
        "-i", str(media_path),
        "-vn",
        "-ac", "1",
        "-ar", str(sample_rate),
        "-f", "s16le",
        "-acodec", "pcm_s16le",
        "pipe:1",
    ]
    res = subprocess.run(cmd, capture_output=True)
    if res.returncode != 0:
        raise RuntimeError(f"FFmpeg PCM extraction failed: {res.stderr.decode('utf-8', errors='replace')}")
    raw = res.stdout
    count = len(raw) // 2
    if count == 0:
        raise RuntimeError(f"No PCM audio samples extracted from {media_path}")
    ints = struct.unpack(f"<{count}h", raw[: count * 2])
    return [s / 32768.0 for s in ints]


def _dft_magnitude(samples: list[float], target_hz: float, sample_rate: int = SAMPLE_RATE) -> float:
    """Compute normalized single-bin DFT magnitude at target_hz using Python stdlib only."""
    n = len(samples)
    if n == 0:
        return 0.0
    step = -2.0 * math.pi * target_hz / sample_rate
    real = 0.0
    imag = 0.0
    for i, x in enumerate(samples):
        angle = step * i
        real += x * math.cos(angle)
        imag += x * math.sin(angle)
    return (2.0 / n) * math.hypot(real, imag)


class _ToneFakeTTSProvider(FakeTTSProvider):
    """FakeTTSProvider returning a pure sine wave MP3 tone."""

    def __init__(self, freq_hz: float = 300.0, duration_s: float = 2.0, ffmpeg_exe: str | None = None):
        super().__init__()
        self.freq_hz = freq_hz
        self.duration_s = duration_s
        self.ffmpeg_exe = ffmpeg_exe

    def generate_voiceover(
        self,
        text: str,
        output_path: Union[str, Path],
        voice: Optional[str] = None,
        rate: Optional[str] = None,
    ) -> Path:
        _ = (text, voice, rate)
        return _make_tone_mp3(Path(output_path), freq_hz=self.freq_hz, duration_s=self.duration_s, ffmpeg_exe=self.ffmpeg_exe)


class TestSyncMergeAudioReplacement(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.base_dir = Path(self.tmp_dir.name)
        self.ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()

    def tearDown(self):
        self.tmp_dir.cleanup()

    def test_clip_audio_is_replaced_by_voiceover(self):
        """Output final_video.mp4 must contain 300 Hz voiceover and suppress 1000 Hz clip audio."""
        spec = RunSpec(mode="generate", topic="Audio Replacement Check")
        run_id = create_run(spec, base_dir=self.base_dir)
        run_dir = self.base_dir / run_id
        task = AgentTask(run_id=run_id, run_dir=str(run_dir), spec=spec)

        # Write content/plan.json
        content_dir = run_dir / "content"
        content_dir.mkdir(parents=True, exist_ok=True)
        plan_data = {
            "title": "Audio Test",
            "topic": "Audio Replacement Check",
            "scenes": [
                {
                    "id": 1,
                    "narration": "Testing complete audio replacement in sync merge.",
                    "visual_prompt": "Simple dark blue frame",
                    "duration_hint_s": 2.0,
                }
            ],
        }
        (content_dir / "plan.json").write_text(json.dumps(plan_data), encoding="utf-8")

        # Write video_gen clip WITH distinctive 1000 Hz sine wave audio
        video_dir = run_dir / "video_gen"
        video_dir.mkdir(parents=True, exist_ok=True)
        clip_path = video_dir / "scene_1.mp4"
        _make_tone_mp4(clip_path, freq_hz=1000.0, duration_s=2.0, ffmpeg_exe=self.ffmpeg_exe)

        # Sanity-check that the input clip genuinely contains 1000 Hz and not 300 Hz
        src_samples = _extract_mono_pcm_samples(clip_path, self.ffmpeg_exe)
        src_300 = _dft_magnitude(src_samples, 300.0)
        src_1000 = _dft_magnitude(src_samples, 1000.0)
        self.assertGreater(src_1000, 0.05, f"Input clip missing 1000 Hz tone: {src_1000}")
        self.assertGreater(src_1000, src_300 * 10.0)

        clips_data = {
            "engine": "google_video",
            "clips": [
                {
                    "scene_id": 1,
                    "path": "video_gen/scene_1.mp4",
                    "duration_s": 2.0,
                    "width": 108,
                    "height": 192,
                    "provider": "google_video",
                }
            ],
        }
        (video_dir / "clips.json").write_text(json.dumps(clips_data), encoding="utf-8")

        # Run SyncMergeAgent with 300 Hz voiceover TTS
        tts = _ToneFakeTTSProvider(freq_hz=300.0, duration_s=2.0, ffmpeg_exe=self.ffmpeg_exe)
        transcriber = FakeTranscriber()
        agent = SyncMergeAgent(tts_provider=tts, transcriber_provider=transcriber)
        res = agent.run(task)

        self.assertEqual(res.status, "ok", msg=f"SyncMergeAgent failed: {res.error}")

        final_video = run_dir / "sync_merge" / "final_video.mp4"
        self.assertTrue(final_video.is_file())

        # Analyze output audio track via DFT magnitude at 300 Hz vs 1000 Hz
        out_samples = _extract_mono_pcm_samples(final_video, self.ffmpeg_exe)
        out_300 = _dft_magnitude(out_samples, 300.0)
        out_1000 = _dft_magnitude(out_samples, 1000.0)

        self.assertGreater(out_300, 0.05, f"Expected strong 300 Hz voiceover tone, got {out_300:.6f}")
        self.assertLess(out_1000, 0.005, f"Expected 1000 Hz clip audio suppressed/absent, got {out_1000:.6f}")
        self.assertGreater(
            out_300,
            out_1000 * 20.0,
            f"Voiceover (300 Hz={out_300:.6f}) did not dominate clip audio (1000 Hz={out_1000:.6f})",
        )


if __name__ == "__main__":
    unittest.main()
