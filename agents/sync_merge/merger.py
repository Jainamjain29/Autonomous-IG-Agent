"""FFmpeg video processing, slow+freeze fitting, 1080x1920 blur-fill, and final assembly."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

import imageio_ffmpeg


class VideoMerger:
    """Handles clip trimming/slow+freeze, 1080x1920 blur fill, concatenation, and final assembly."""

    def __init__(self, ffmpeg_exe: Optional[str] = None):
        self.ffmpeg_exe = (ffmpeg_exe or imageio_ffmpeg.get_ffmpeg_exe()).replace("\\", "/")
        self.last_fit_stats: Dict[str, Any] = {}

    def probe_duration(self, media_path: Union[str, Path]) -> float:
        """Probe media duration in seconds via FFmpeg stderr output."""
        p_str = str(Path(media_path).resolve()).replace("\\", "/")
        cmd = [self.ffmpeg_exe, "-i", p_str]
        res = subprocess.run(cmd, capture_output=True, text=True)
        m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", res.stderr)
        if m:
            h, mn, s = m.groups()
            return round(int(h) * 3600 + int(mn) * 60 + float(s), 3)
        return 0.0

    def fit_clip_to_duration(
        self,
        clip_path: Union[str, Path],
        target_duration_s: float,
        output_path: Union[str, Path],
    ) -> Path:
        """Fit clip to target T.
        
        Rules:
        - Longer or equal (L >= T): trim to T.
        - Shorter (L < T): slow down by T/L capped at 1.5x, then hold last frame (tpad stop_mode=clone)
          for the remainder. NO LOOPING.
        """
        clip_p = Path(clip_path).resolve()
        out_p = Path(output_path).resolve()
        out_p.parent.mkdir(parents=True, exist_ok=True)

        clip_str = str(clip_p).replace("\\", "/")
        out_str = str(out_p).replace("\\", "/")

        target_dur = max(0.1, round(float(target_duration_s), 3))
        clip_dur = self.probe_duration(clip_p)
        if clip_dur <= 0:
            clip_dur = 1.0

        if clip_dur >= target_dur:
            # Case 1: Trim
            slow_factor = 1.0
            freeze_dur = 0.0
            cmd = [
                self.ffmpeg_exe,
                "-y",
                "-i", clip_str,
                "-t", f"{target_dur:.3f}",
                "-c:v", "libx264",
                "-pix_fmt", "yuv420p",
                "-r", "30",
                "-an",
                out_str,
            ]
        else:
            # Case 2: Slow down capped at 1.5x, then hold last frame
            slow_factor = min(target_dur / clip_dur, 1.5)
            slow_dur = clip_dur * slow_factor
            freeze_dur = max(0.0, target_dur - slow_dur)

            filters = [f"setpts={slow_factor:.6f}*PTS", "fps=30"]
            if freeze_dur > 0.001:
                filters.append(f"tpad=stop_mode=clone:stop_duration={freeze_dur:.3f}s")
            filters.append(f"trim=duration={target_dur:.3f}")
            filters.append("fps=30")

            vf = ",".join(filters)
            cmd = [
                self.ffmpeg_exe,
                "-y",
                "-i", clip_str,
                "-vf", vf,
                "-t", f"{target_dur:.3f}",
                "-c:v", "libx264",
                "-pix_fmt", "yuv420p",
                "-r", "30",
                "-an",
                out_str,
            ]

        res = subprocess.run(cmd, capture_output=True, text=True)
        if res.returncode != 0:
            raise RuntimeError(f"FFmpeg fit_clip_to_duration failed for {clip_p}: {res.stderr}")

        self.last_fit_stats = {
            "clip_duration_s": round(clip_dur, 3),
            "target_duration_s": round(target_dur, 3),
            "slow_factor": round(slow_factor, 3),
            "freeze_s": round(freeze_dur, 3),
        }

        return out_p

    def blur_fill_1080x1920(
        self,
        clip_path: Union[str, Path],
        output_path: Union[str, Path],
    ) -> Path:
        """Scale clip to fit inside 1080x1920 with empty space filled by a blurred, zoomed copy.
        
        Filter:
        split -> scale-to-cover + crop + boxblur -> overlay scaled-to-fit, centered.
        No content is cropped, and no black bars exist.
        """
        clip_p = Path(clip_path).resolve()
        out_p = Path(output_path).resolve()
        out_p.parent.mkdir(parents=True, exist_ok=True)

        clip_str = str(clip_p).replace("\\", "/")
        out_str = str(out_p).replace("\\", "/")

        filter_graph = (
            "[0:v]split=2[bg_in][fg_in];"
            "[bg_in]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,boxblur=25:5[bg];"
            "[fg_in]scale=1080:1920:force_original_aspect_ratio=decrease[fg];"
            "[bg][fg]overlay=(W-w)/2:(H-h)/2"
        )

        cmd = [
            self.ffmpeg_exe,
            "-y",
            "-i", clip_str,
            "-filter_complex", filter_graph,
            "-c:v", "libx264",
            "-pix_fmt", "yuv420p",
            "-r", "30",
            "-an",
            out_str,
        ]

        res = subprocess.run(cmd, capture_output=True, text=True)
        if res.returncode != 0:
            raise RuntimeError(f"FFmpeg blur_fill_1080x1920 failed for {clip_p}: {res.stderr}")

        return out_p

    def concatenate_clips(
        self,
        clip_paths: List[Union[str, Path]],
        output_path: Union[str, Path],
        work_dir: Optional[Union[str, Path]] = None,
    ) -> Path:
        """Concatenate multiple video clips sequentially into a single video."""
        out_p = Path(output_path).resolve()
        out_p.parent.mkdir(parents=True, exist_ok=True)
        work_d = Path(work_dir).resolve() if work_dir else out_p.parent

        if not clip_paths:
            raise ValueError("No clip paths provided for concatenation.")

        if len(clip_paths) == 1:
            shutil.copyfile(str(clip_paths[0]), str(out_p))
            return out_p

        list_file = work_d / "concat_list.txt"
        with open(list_file, "w", encoding="utf-8") as f:
            for clip in clip_paths:
                p_str = str(Path(clip).resolve()).replace("\\", "/")
                f.write(f"file '{p_str}'\n")

        list_str = str(list_file).replace("\\", "/")
        out_str = str(out_p).replace("\\", "/")

        cmd = [
            self.ffmpeg_exe,
            "-y",
            "-f", "concat",
            "-safe", "0",
            "-i", list_str,
            "-c:v", "libx264",
            "-pix_fmt", "yuv420p",
            "-r", "30",
            "-an",
            out_str,
        ]

        res = subprocess.run(cmd, capture_output=True, text=True)
        if res.returncode != 0:
            raise RuntimeError(f"FFmpeg concat failed: {res.stderr}")

        return out_p

    def assemble_final_reel(
        self,
        video_path: Union[str, Path],
        audio_path: Union[str, Path],
        ass_path: Optional[Union[str, Path]],
        output_path: Union[str, Path],
        target_duration_s: float,
    ) -> Path:
        """Assemble final reel.
        
        Outputs:
        - H.264 yuv420p, 30 fps constant
        - AAC 48 kHz (-ar 48000 -b:a 192k)
        - +faststart
        - -preset veryfast -crf 20
        - final duration = voiceover duration +/- 0.10s
        - FFmpeg paths use forward slashes
        - Burn subtitles with cwd = sync_merge folder and relative file name
        """
        video_p = Path(video_path).resolve()
        audio_p = Path(audio_path).resolve()
        out_p = Path(output_path).resolve()
        work_d = out_p.parent
        work_d.mkdir(parents=True, exist_ok=True)

        if not video_p.exists():
            raise FileNotFoundError(f"Input video not found: {video_p}")
        if not audio_p.exists():
            raise FileNotFoundError(f"Input audio not found: {audio_p}")

        video_str = str(video_p).replace("\\", "/")
        audio_str = str(audio_p).replace("\\", "/")
        dur_str = f"{target_duration_s:.3f}"

        cmd = [
            self.ffmpeg_exe,
            "-y",
            "-i", video_str,
            "-i", audio_str,
        ]

        # Check if ASS subtitle file exists and is non-empty
        burn_ass = False
        if ass_path:
            ass_p = Path(ass_path).resolve()
            if ass_p.exists() and ass_p.stat().st_size > 0:
                with open(ass_p, "r", encoding="utf-8", errors="ignore") as f:
                    content = f.read().strip()
                if "[Events]" in content and "Dialogue:" in content:
                    burn_ass = True
                    # Local relative copy in work_d
                    local_ass = work_d / ass_p.name
                    if ass_p != local_ass:
                        shutil.copyfile(str(ass_p), str(local_ass))
                    # Use relative filename with forward slashes
                    cmd.extend(["-vf", f"ass={local_ass.name}"])

        cmd.extend([
            "-c:v", "libx264",
            "-pix_fmt", "yuv420p",
            "-r", "30",
            "-preset", "veryfast",
            "-crf", "20",
            "-c:a", "aac",
            "-ar", "48000",
            "-b:a", "192k",
            "-movflags", "+faststart",
            "-t", dur_str,
            out_p.name,
        ])

        res = subprocess.run(cmd, cwd=str(work_d), capture_output=True, text=True)
        if res.returncode != 0:
            raise RuntimeError(f"FFmpeg assembly failed: {res.stderr}")

        if not out_p.exists() or out_p.stat().st_size == 0:
            raise RuntimeError(f"FFmpeg assembly produced empty output at {out_p}")

        return out_p
