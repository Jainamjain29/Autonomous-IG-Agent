"""Sync Merge Agent implementation.

Synthesizes per-scene voiceover with 0.20s silence, measures exact cumulative scene timings,
transcribes full audio with Whisper for clamped 2-4 word subtitles (SRT and ASS with word highlights),
fits clips to scene durations (trim or slow down capped at 1.5x + last frame freeze, no looping),
applies 1080x1920 blur fill, and merges the final video reel.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict, List, Optional

from core.agent import BaseAgent
from core.contracts import AgentResult, AgentTask
from core.runfolder import append_event
from agents.sync_merge.alignment import calculate_cumulative_scene_timings
from agents.sync_merge.merger import VideoMerger
from agents.sync_merge.subtitles import (
    FakeTranscriber,
    TimedWord,
    TranscriberProvider,
    WhisperTranscriber,
    align_words_to_script,
    clamp_words_to_scene,
    chunk_scene_words,
    generate_ass_content,
    generate_srt_content,
    hold_chunk_gaps,
    tokenize_script,
)
from agents.sync_merge.tts import (
    EdgeTTSProvider,
    FakeTTSProvider,
    TTSProvider,
    concatenate_audio_files,
    generate_silence_audio,
)


class SyncMergeAgent(BaseAgent):
    """Synthesizes voiceover, aligns scene timing with Whisper, and renders final video."""

    def __init__(
        self,
        tts_provider: Optional[TTSProvider] = None,
        transcriber_provider: Optional[TranscriberProvider] = None,
        video_merger: Optional[VideoMerger] = None,
    ):
        super().__init__(name="sync_merge")
        self.tts_provider = tts_provider
        self.transcriber_provider = transcriber_provider
        self.video_merger = video_merger or VideoMerger()

    def _resolve_tts(self, task: AgentTask) -> TTSProvider:
        if self.tts_provider is not None:
            return self.tts_provider
        if "tts_provider" in task.inputs and isinstance(task.inputs["tts_provider"], TTSProvider):
            return task.inputs["tts_provider"]
        if os.environ.get("SYNC_MERGE_FAKE_TTS") == "1":
            return FakeTTSProvider()
        return EdgeTTSProvider()

    def _resolve_transcriber(self, task: AgentTask) -> TranscriberProvider:
        if self.transcriber_provider is not None:
            return self.transcriber_provider
        if "transcriber_provider" in task.inputs and isinstance(task.inputs["transcriber_provider"], TranscriberProvider):
            return task.inputs["transcriber_provider"]
        if os.environ.get("SYNC_MERGE_FAKE_WHISPER") == "1":
            return FakeTranscriber()
        return WhisperTranscriber()

    def run(self, task: AgentTask) -> AgentResult:
        try:
            agent_dir = self.get_agent_dir(task)
            run_dir = Path(task.run_dir)

            # 1. Read content/plan.json
            if (run_dir / "content" / "plan.json").exists():
                plan = self.read_input_json(task, "content", "plan.json")
            elif "plan" in task.inputs:
                plan = task.inputs["plan"]
            else:
                return AgentResult(
                    status="failed",
                    error="Input file not found: content/plan.json",
                    summary="SyncMergeAgent requires content/plan.json from Content Agent.",
                )

            # 2. Read video_gen/clips.json
            if (run_dir / "video_gen" / "clips.json").exists():
                clips_data = self.read_input_json(task, "video_gen", "clips.json")
                clips = clips_data.get("clips", [])
            elif "clips" in task.inputs:
                clips = task.inputs["clips"]
            else:
                return AgentResult(
                    status="failed",
                    error="Input file not found: video_gen/clips.json",
                    summary="SyncMergeAgent requires video_gen/clips.json from Video Gen Agent.",
                )

            # 3. Validate scene narrations and clip count
            scenes: List[Dict[str, Any]] = plan.get("scenes", [])
            if not scenes:
                return AgentResult(
                    status="failed",
                    error="No scenes found in plan.json",
                    summary="Content plan contains zero scenes.",
                )

            if len(scenes) != len(clips):
                return AgentResult(
                    status="failed",
                    error=f"Scene count ({len(scenes)}) does not match clip count ({len(clips)})",
                    summary=f"Mismatched counts: {len(scenes)} scenes vs {len(clips)} clips.",
                )

            for s in scenes:
                narration = str(s.get("narration", "")).strip()
                if not narration:
                    sid = s.get("id", "unknown")
                    return AgentResult(
                        status="failed",
                        error=f"Scene {sid} has empty narration",
                        summary=f"Empty narration encountered in scene {sid}.",
                    )

            # Validate clip file paths on disk
            resolved_clips = []
            for c in clips:
                p = Path(c.get("path", ""))
                if not p.is_absolute():
                    p = run_dir / p
                if not p.exists():
                    return AgentResult(
                        status="failed",
                        error=f"Clip file not found: {p}",
                        summary=f"Video clip referenced in clips.json does not exist: {p}",
                    )
                resolved_clips.append({"scene_id": c.get("scene_id", 1), "path": p})

            # 4. Generate Voiceover per scene + 0.20s silence, measure with ffprobe
            tts = self._resolve_tts(task)
            voice = task.spec.extra.get("voice") if task.spec.extra else None
            rate = task.spec.extra.get("speech_rate") if task.spec.extra else None

            scene_ids: List[Any] = []
            measured_durations: List[float] = []
            audio_segments_to_concat: List[Path] = []

            for i, scene in enumerate(scenes):
                sid = scene.get("id", i + 1)
                narration = scene.get("narration", "").strip()

                scene_audio_path = agent_dir / f"scene_{sid}_tts.mp3"
                tts.generate_voiceover(narration, scene_audio_path, voice=voice, rate=rate)

                # Measure with ffprobe
                dur = self.video_merger.probe_duration(scene_audio_path)
                if dur <= 0:
                    return AgentResult(
                        status="failed",
                        error=f"Failed to measure audio duration for scene {sid}",
                        summary=f"Measured duration was {dur} for {scene_audio_path}.",
                    )

                scene_ids.append(sid)
                measured_durations.append(dur)

                # Generate 0.20s silence
                silence_path = agent_dir / f"scene_{sid}_silence.mp3"
                generate_silence_audio(0.20, silence_path)

                audio_segments_to_concat.append(scene_audio_path)
                audio_segments_to_concat.append(silence_path)

            # Concatenate all into full voiceover.mp3
            full_voiceover_path = agent_dir / "voiceover.mp3"
            concatenate_audio_files(audio_segments_to_concat, full_voiceover_path)

            total_voiceover_dur = self.video_merger.probe_duration(full_voiceover_path)
            if total_voiceover_dur <= 0:
                total_voiceover_dur = sum(measured_durations) + len(scenes) * 0.20

            # 5. Calculate cumulative scene timings strictly from measured durations + silence
            scene_timings = calculate_cumulative_scene_timings(
                scene_ids=scene_ids,
                measured_durations_s=measured_durations,
                silence_duration_s=0.20,
            )

            # 6. Whisper runs once on full voiceover for word timestamps
            full_prompt = " ".join(s["narration"].strip() for s in scenes)
            transcriber = self._resolve_transcriber(task)
            whisper_words = transcriber.transcribe_words(full_voiceover_path, prompt_text=full_prompt)
            words = (
                align_words_to_script(whisper_words, full_prompt)
                if full_prompt.strip()
                else whisper_words
            )

            # Clamp words into their scene windows and chunk into 2-4 words
            all_chunks = []
            chunk_counter = 1

            # Assign script-aligned words strictly by each scene's word count so
            # boundary words never bleed across scenes.
            scene_token_lists = [tokenize_script(str(s.get("narration", ""))) for s in scenes]
            scene_word_counts = [len(toks) for toks in scene_token_lists]
            use_count_assignment = bool(full_prompt.strip()) and len(words) == sum(scene_word_counts)
            word_offset = 0

            for i, timing in enumerate(scene_timings):
                sid = timing["scene_id"]
                s_start = timing["start_s"]
                s_end = timing["end_s"]

                if use_count_assignment:
                    count = scene_word_counts[i]
                    scene_words = list(words[word_offset : word_offset + count])
                    word_offset += count
                else:
                    # Fallback only when script text is empty or aligned count mismatches
                    scene_words = [
                        w for w in words
                        if (s_start - 0.10 <= w.start_s < s_end + 0.10)
                    ]

                    # Fallback if Whisper word timing shifted: generate from scene narration
                    if not scene_words:
                        narr_words = scene_token_lists[i]
                        w_dur = max(0.2, (measured_durations[i]) / max(1, len(narr_words)))
                        for w_idx, nw in enumerate(narr_words):
                            w_s = s_start + w_idx * w_dur
                            w_e = min(s_end - 0.20, w_s + w_dur * 0.85)
                            scene_words.append(TimedWord(word=nw, start_s=round(w_s, 3), end_s=round(w_e, 3)))

                # Clamp words strictly to scene window (preserving monotonic order)
                clamped_words = clamp_words_to_scene(scene_words, s_start, s_end)

                # Chunk into 2-4 words
                chunks = chunk_scene_words(clamped_words, scene_id=sid, start_chunk_idx=chunk_counter)
                all_chunks.extend(chunks)
                chunk_counter += len(chunks)

            # Hold short intra-scene gaps (< 1.0s) and extend last cue per scene to scene end
            all_chunks = hold_chunk_gaps(all_chunks, scene_timings)

            # Generate and write SRT & ASS
            srt_content = generate_srt_content(all_chunks)
            srt_path = self.write_output_file(task, "subtitles.srt", srt_content)

            ass_content = generate_ass_content(all_chunks)
            ass_path = self.write_output_file(task, "subtitles.ass", ass_content)

            # 7. Fit clips to target T (trim or slow down capped at 1.5x + last frame freeze, no looping)
            # and apply 1080x1920 blur fill
            processed_clips: List[Path] = []
            for i, timing in enumerate(scene_timings):
                sid = timing["scene_id"]
                target_T = timing["end_s"] - timing["start_s"]

                raw_clip_path = resolved_clips[i]["path"]

                # Step 7a: Fit clip to duration (trim or slow+freeze)
                fitted_path = agent_dir / f"scene_{sid}_fitted.mp4"
                self.video_merger.fit_clip_to_duration(
                    clip_path=raw_clip_path,
                    target_duration_s=target_T,
                    output_path=fitted_path,
                )

                fit_stats = dict(getattr(self.video_merger, "last_fit_stats", {}) or {})
                timing["clip_duration_s"] = fit_stats.get("clip_duration_s", 0.0)
                timing["target_duration_s"] = fit_stats.get("target_duration_s", round(target_T, 3))
                timing["slow_factor"] = fit_stats.get("slow_factor", 1.0)
                timing["freeze_s"] = fit_stats.get("freeze_s", 0.0)

                fit_summary = (
                    f"[sync_merge] scene {sid} fit: "
                    f"clip={timing['clip_duration_s']:.3f}s "
                    f"target={timing['target_duration_s']:.3f}s "
                    f"slow={timing['slow_factor']:.3f}x "
                    f"freeze={timing['freeze_s']:.3f}s"
                )
                print(fit_summary)
                append_event(
                    run_dir,
                    "sync_merge_clip_fit",
                    {
                        "scene_id": sid,
                        "clip_duration_s": timing["clip_duration_s"],
                        "target_duration_s": timing["target_duration_s"],
                        "slow_factor": timing["slow_factor"],
                        "freeze_s": timing["freeze_s"],
                    },
                )

                # Step 7b: 1080x1920 blur fill
                blur_filled_path = agent_dir / f"scene_{sid}_blurfill.mp4"
                self.video_merger.blur_fill_1080x1920(
                    clip_path=fitted_path,
                    output_path=blur_filled_path,
                )

                processed_clips.append(blur_filled_path)

            # 8. Concatenate processed scene clips
            combined_video_path = agent_dir / "combined_scenes.mp4"
            self.video_merger.concatenate_clips(
                clip_paths=processed_clips,
                output_path=combined_video_path,
                work_dir=agent_dir,
            )

            # 9. Final assemble: burn ASS, mux AAC 48kHz, H.264 30fps yuv420p +faststart -preset veryfast -crf 20
            final_video_path = agent_dir / "final_video.mp4"
            self.video_merger.assemble_final_reel(
                video_path=combined_video_path,
                audio_path=full_voiceover_path,
                ass_path=ass_path,
                output_path=final_video_path,
                target_duration_s=total_voiceover_dur,
            )

            # 10. Write output.json strictly matching README contract
            output_payload = {
                "video_path": "sync_merge/final_video.mp4",
                "audio_path": "sync_merge/voiceover.mp3",
                "srt_path": "sync_merge/subtitles.srt",
                "duration_s": round(total_voiceover_dur, 2),
                "scene_timings": scene_timings,
            }
            output_json_path = self.write_output_json(task, "output.json", output_payload)

            return AgentResult(
                status="ok",
                outputs={
                    "output_json": str(output_json_path),
                    "video": str(final_video_path),
                    "audio": str(full_voiceover_path),
                    "srt": str(srt_path),
                },
                summary=f"Rendered final video ({total_voiceover_dur:.1f}s) across {len(scene_timings)} scenes with voiceover, blur fill, and highlighted subtitles.",
            )

        except Exception as e:
            return AgentResult(
                status="failed",
                error=str(e),
                summary=f"SyncMergeAgent execution failed: {e}",
            )
