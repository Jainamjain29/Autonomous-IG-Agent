# Sync Merge Agent

The Sync Merge Agent generates audio from voiceover narration, aligns scene durations with word-level speech timestamps, and merges audio, video, and burnt subtitles.

## Contract Specification

### Inputs
- Reads `content/plan.json` produced by Content Agent.
- Reads `video_gen/clips.json` produced by Video Gen Agent.
In existing-video mode the runner skips this agent.

### Primary Output File
`sync_merge/output.json` written inside the run folder (`task.run_dir/sync_merge/output.json`).

### Exact Output JSON Fields
```json
{
  "video_path": "sync_merge/final_video.mp4",
  "audio_path": "sync_merge/voiceover.mp3",
  "srt_path": "sync_merge/subtitles.srt",
  "duration_s": 28.5,
  "scene_timings": [
    {
      "scene_id": 1,
      "start_s": 0.0,
      "end_s": 5.2
    }
  ]
}
```

## Audio Replacement & QC Encoding Guarantees
- Input clips produced by external engines (such as `google_video` / Gemini Omni) may contain their own audio track. Sync & Merge maps **only** the generated voiceover audio into `sync_merge/final_video.mp4` (verified by `tests/agents/sync_merge/test_audio_replacement.py`).
- Final MP4 output uses `-movflags +faststart` so normal-mode QC faststart checks pass out of the box.
