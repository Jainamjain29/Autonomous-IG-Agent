# Video Gen Agent

The Video Gen Agent generates individual video clips for each planned scene through a pluggable engine layer.

## Available Engines
- `ai_code` (**default**, legacy alias: `claude_code`): AI-coded standalone HTML/CSS/SVG animations rendered deterministically to 1080x1920 MP4 via headless Playwright and FFmpeg. All LLM calls go through `core.llm.complete(agent="video_gen", ...)` with no hard-coded model name, so whatever model is configured in AI Settings for `video_gen` is used.
- `veo`: Direct Gemini Veo REST API engine using `requests` (no extra SDK). Resolves `GEMINI_API_KEY` from AI Settings or `.env`, probes available Veo models dynamically via `list_veo_models()`, polls long-running operations, downloads and probes the real video file, and enforces `veo_max_clips` / `veo_cost_cap_usd` before any generation HTTP call.
- `placeholder`: Local synthetic MP4 clips generated with FFmpeg for dry runs and unit tests (no network, no LLM).
- `api_template` (not registered): Reference interface skeleton in `providers/api_template.py` for future external video APIs (Runway, Luma, Kling).

The legacy browser scraper engine has been removed. Playwright remains required for `ai_code` local HTML rendering.

## Engine Resolution Order
1. Run override: `spec.video_engine` (fallback: run-level `video.provider` in `spec.extra` / `spec.video` / `spec.yaml`)
2. Per-user setting: `core.settings.service.get_video_settings()["video_engine"]`
3. Default: `ai_code`

Legacy alias `claude_code` normalizes to `ai_code`.

## Contract Specification

### Inputs
- Reads `content/plan.json` produced by Content Agent.
- `task.spec.character_text` / `task.spec.character_image`: (Optional) Character description and reference image for consistency.
- `task.spec.video_engine`: (Optional) Per-run engine override.

### Primary Output File
`video_gen/clips.json` written inside the run folder (`task.run_dir/video_gen/clips.json`).

### Output JSON Fields
```json
{
  "engine": "ai_code",
  "clips": [
    {
      "scene_id": 1,
      "path": "video_gen/clips/scene_1.mp4",
      "duration_s": 5.0,
      "width": 1080,
      "height": 1920,
      "provider": "ai_code"
    }
  ]
}
```

When `engine` is `"veo"`, `clips.json` also includes:
- `"estimated_cost_usd"`: estimated total cost based on clips needing generation and `veo_cost_per_clip_usd`.
- `"veo_model"`: resolved Veo model name returned by the Gemini model list API.
