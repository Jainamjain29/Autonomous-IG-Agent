# Video Gen Agent

The Video Gen Agent generates individual video clips for each planned scene through a pluggable engine layer.

## Available Engines
- `ai_code` (**default**, legacy alias: `claude_code`): AI-coded standalone HTML/CSS/SVG animations rendered deterministically to 1080x1920 MP4 via headless Playwright and FFmpeg. All LLM calls go through `core.llm.complete(agent="video_gen", ...)` with no hard-coded model name, so whatever model is configured in AI Settings for `video_gen` is used.
- `google_video` (legacy alias: `veo`): Gemini Omni Interactions REST API engine using `requests` (no extra SDK). Resolves `GEMINI_API_KEY` from AI Settings or `.env`, sends it strictly via the `x-goog-api-key` header (never in URLs), probes available Omni models dynamically via `list_google_video_models()`, handles both inline base64 `"data"` and Gemini Files API `"uri"` delivery (polling `GET /v1beta/files/{id}` until `ACTIVE`), probes the real video file, and enforces clip count and duration-based cost caps before and during execution.
- `placeholder`: Local synthetic MP4 clips generated with FFmpeg for dry runs and unit tests (no network, no LLM).
- `api_template` (not registered): Reference interface skeleton in `providers/api_template.py` for future external video APIs (Runway, Luma, Kling).

The legacy browser scraper engine has been removed. Playwright remains required for `ai_code` local HTML rendering.

## Gemini Omni Model Note
Per Google's live docs (`https://ai.google.dev/gemini-api/docs/omni`), `gemini-omni-1.1-flash` is deprecated and routes to `gemini-omni-1.2-flash` at 1.2 Flash rates. Accordingly, `DEFAULT_GOOGLE_VIDEO_MODEL` is set to `"gemini-omni-1.2-flash"` (still editable in AI Settings / `config/agents.yaml` and validated against the live `/v1beta/models` list before generating).

## Engine Resolution Order
1. Run override: `spec.video_engine` (fallback: run-level `video.provider` in `spec.extra` / `spec.video` / `spec.yaml`)
2. Per-user setting: `core.settings.service.get_video_settings()["video_engine"]`
3. Default: `ai_code`

Legacy aliases resolve automatically (`claude_code` → `ai_code`, `veo` → `google_video`).

## Cost Guard & Retry Policy (`google_video`)
- Each scene's duration hint is rounded **UP** (`math.ceil`) to a whole second and clamped to `[3, 10]` (default `5s` if missing/invalid).
- Pre-flight check: `clip_count <= google_video_max_clips` and `sum(clamped_durations) * google_video_cost_per_second_usd <= google_video_cost_cap_usd` before the first HTTP request.
- Running cap: every **accepted** request (HTTP 2xx) is counted toward the cap immediately, even if subsequent file processing or download fails. Subsequent scenes are refused if adding their estimated cost would exceed `google_video_cost_cap_usd`.
- Retries: `GoogleVideoProvider` retries **at most once**, ONLY on HTTP `429` or `5xx`, and **never** on `requests.Timeout` / read timeout. `ENGINE_RETRIES["google_video"] = 0` so the outer agent loop does not retry Omni requests.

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

When `engine` is `"google_video"`, `clips.json` also includes:
- `"estimated_cost_usd"`: cumulative estimated cost of accepted requests (`sum(clamped_durations) * google_video_cost_per_second_usd`).
- `"google_video_model"`: resolved Gemini Omni model ID validated against the live model list.
- `"google_video_resolution"`: requested output resolution (`360p`, `720p`, `1080p`, or `4k`).
