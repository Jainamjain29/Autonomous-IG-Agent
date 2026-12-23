# Video Gen Agent Build Log

## Step 0: Stub Setup
- Created package structure, contract documentation, and stub agent.
- Output specification defined for `video_gen/clips.json`.
- Stub returns `status="failed"`, `error="not implemented"`.

## Build 1/5: Engine Layer, AI Code (Default), Placeholder, Tests
- Added `agents/video_gen/defaults.py` (default resolution 1080x1920, 30 FPS, clamped durations 2.0s–15.0s, retry budgets).
- Added `agents/video_gen/probe.py` (real `ffprobe` probing with `ffmpeg -i` fallback via `imageio_ffmpeg`).
- Added `agents/video_gen/providers/base.py` (`Capabilities`, `ClipInfo`, `CharacterModel`, `VideoProvider`, engine registry).
- Added `agents/video_gen/providers/api_template.py` (unregistered reference skeleton for future Runway / Luma / Kling API integrations).
- Added `agents/video_gen/providers/placeholder.py` (synthetic MP4 clips via `core.testing.make_tiny_mp4`).
- Added `agents/video_gen/agent.py` (orchestration, resumable clip detection, retries, probing, event logging, `clips.json`).
- Note: An experimental legacy browser scraper engine originally added in Build 1/5 was subsequently removed in the Video Engine Refactor below.

## Real Run 3/5: Character Slot, ID Fix, Watchdog, Sample Runs
- Replaced old stub behavior test with `test_missing_plan_json_fails` checking clear error naming `plan.json`.
- Implemented `{{CHARACTER}}` consistency slot contract in the AI-coded HTML engine:
  - Scene HTML places `{{CHARACTER}}` inside an animated wrapper container.
  - Replaced identically across all scenes with `character.svg` or `<img src="data:...">`.
  - Never sends raw SVG or base64 bytes in scene prompt messages.
- Preserved string and integer scene IDs exactly as given in `clips.json`.
- Added 300s wall-clock render watchdog (`RENDER_TIMEOUT_S = 300`) that closes Playwright browser and kills FFmpeg on timeout.
- Added per-engine retry budget in `defaults.py`.
- Added `agents/video_gen/run_sample.py` CLI helper.

## Fix 2/5: Test Discovery & Scope Verification
- Added `tests/agents/video_gen/__init__.py` for clean unittest package discovery.
- Kept changes strictly scoped to `agents/video_gen/` and `tests/agents/video_gen/`.

## Video Engine Refactor: Remove Legacy Browser Scraper, Rename to `ai_code`, Add Direct Google Video Engine
- Deleted the legacy browser scraper provider, its selector map, and its test module.
- Renamed `claude_code` → `ai_code` (`AICodeProvider`, `name="ai_code"`) with backwards-compatible alias `"claude_code" -> "ai_code"`.
- All `ai_code` LLM calls go through `core.llm.complete(agent="video_gen", ...)` with no hard-coded model name.
- Engine resolution order: `spec.video_engine` > `core.settings.service.get_video_settings()["video_engine"]` > `defaults.DEFAULT_PROVIDER` (`"ai_code"`).

## Gemini Omni Migration (`google_video`)

### Live Docs Finding
- Per `https://ai.google.dev/gemini-api/docs/omni`:
  - `gemini-omni-1.1-flash` is deprecated and no longer selectable in Google AI Studio; API requests route to `gemini-omni-1.2-flash` at Gemini Omni 1.2 Flash rates.
  - Default model is therefore set to `DEFAULT_GOOGLE_VIDEO_MODEL = "gemini-omni-1.2-flash"` (still editable and validated against the live `/v1beta/models` list before generating).
  - Interactions API responses deliver video under `steps[]` (`type == "model_output"`) → `content[]` (`type == "video"`) as either base64 `"data"` or Files API `"uri"`.

### Changes Made
1. **Removed legacy Google video provider and replaced with `google_video`**
   - Deleted the previous provider module and its test file; created `agents/video_gen/providers/google_video.py` (`GoogleVideoProvider`, `name="google_video"`).
   - Kept legacy alias mapping `"veo" -> "google_video"` (alongside `"claude_code" -> "ai_code"`) in both `core/settings/service.py` (`VIDEO_ENGINE_ALIASES`) and `agents/video_gen/providers/__init__.py` (`register_alias`).
   - Canonical registry is now `["ai_code", "google_video", "placeholder"]`.

2. **Implemented `GoogleVideoProvider` (`agents/video_gen/providers/google_video.py`)**
   - Uses `requests` directly (no new SDK).
   - Resolves `GEMINI_API_KEY` via `core.settings.service.resolve_api_key("GEMINI_API_KEY")`.
   - Always sends key via `x-goog-api-key` header (never in URL query params) and redacts key from all errors.
   - `list_google_video_models()` queries `GET /v1beta/models` with `nextPageToken` pagination and returns stripped model IDs containing `"omni"` (case-insensitive).
   - Validates configured `google_video_model` against the live list before calling `POST /v1beta/interactions`.
   - Supports both base64 `"data"` output and `"uri"` output (extracts `FILE_ID`, polls `GET /v1beta/files/{FILE_ID}` until `ACTIVE` handling both string and dict `state`, raises cleanly on `FAILED`, downloads clip sending `x-goog-api-key` ONLY to `generativelanguage.googleapis.com`).
   - Probes output MP4 with `probe_video()`.

3. **Settings, Duration Clamping, Cost Guard, and Retry Policy**
   - Added `clamp_scene_duration_s()` in `defaults.py`: rounds UP (`math.ceil`) to whole seconds and clamps to `[3, 10]` (default `5s`).
   - Updated `core/settings/service.py`, `core/settings/__init__.py`, `config/agents.yaml`, `core/llm/gateway.py`, and `dashboard/ai_settings.py` with:
     - `google_video_model` (`"gemini-omni-1.2-flash"`)
     - `google_video_resolution` (`"720p"`; valid: `360p`, `720p`, `1080p`, `4k`)
     - `google_video_cost_per_second_usd` (`0.10`)
     - `google_video_max_clips` (`8`)
     - `google_video_cost_cap_usd` (`5.0`)
   - Pre-flight cost guard checks clip count and `sum(clamped_durations) * google_video_cost_per_second_usd <= google_video_cost_cap_usd` before the first HTTP request.
   - Running cap counts every accepted HTTP 2xx request immediately, even if polling/download/probing fails later, and refuses subsequent scenes that would exceed the cap.
   - Retry policy: retries at most once, ONLY on HTTP `429` or `5xx`, NEVER on `requests.Timeout`. `ENGINE_RETRIES["google_video"] = 0`.
   - `video_gen/clips.json` records `engine`, `estimated_cost_usd`, `google_video_model`, and `google_video_resolution` for `google_video` runs.

4. **Tests**
   - Replaced legacy provider tests with `tests/agents/video_gen/test_google_video.py`.
   - Updated `tests/agents/video_gen/test_agent.py` and `tests/core/test_video_engine_settings.py`.
   - Added `tests/agents/sync_merge/test_audio_replacement.py` verifying via DFT magnitude analysis that `SyncMergeAgent` replaces clip audio with the voiceover track.
