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

## Video Engine Refactor: Remove Legacy Browser Scraper, Rename to `ai_code`, Add `veo`

### Changes Made
1. **Removed legacy browser scraper completely**
   - Deleted the old scraper provider, its selector map, and its test module.
   - Removed all imports, registrations, retry entries, CLI choices, and documentation references.
   - Kept Playwright strictly for local headless HTML rendering in `ai_code`.

2. **Renamed `claude_code` to `ai_code` (with backwards-compatible alias)**
   - Renamed `agents/video_gen/providers/claude_code.py` → `agents/video_gen/providers/ai_code.py` (`AICodeProvider`, `name="ai_code"`).
   - Registered `"ai_code"` as the canonical engine and `"claude_code"` as a registry alias pointing to `AICodeProvider` (`list_providers()` returns canonical engines only: `["ai_code", "placeholder", "veo"]`).
   - All LLM calls go through `core.llm.complete(agent="video_gen", ...)` with NO `model=` kwarg, using whatever model AI Settings configures for `video_gen` (Claude, Gemini, or any `openai_compat` provider).
   - Preserved `{{CHARACTER}}` slot, `design_kit.json`, `character.svg`, network sandbox, 300s render watchdog, retry feedback, and Playwright rendering.
   - Updated `defaults.py`: `DEFAULT_PROVIDER = "ai_code"`, `ENGINE_RETRIES = {"ai_code": 1, "claude_code": 1, "veo": 2, "placeholder": 2}`.

3. **Added `veo` engine (`agents/video_gen/providers/veo.py`)**
   - Direct Gemini REST API calls via `requests` (no new SDK).
   - Key lookup via `core.settings.service.resolve_api_key("GEMINI_API_KEY")` (falling back to env), failing clearly when missing.
   - Added `list_veo_models(api_key=None, timeout_s=30)` calling `GET /v1beta/models` and returning model names containing `"veo"` (case-insensitive, stripped of `"models/"` prefix).
   - Zero hard-coded Veo model names; validates configured `veo_model` against the live list returned by `list_veo_models()` or selects from the returned list if unset (raising a clear error if none are available).
   - Long-running operation start (`POST .../models/{model}:predictLongRunning` with `aspectRatio: "9:16"` and optional `durationSeconds`), polling until `done == true` or `timeout_s`, download (appending key only for unsigned Google API hosts without ever logging it), and real probing via `probe_video()`.
   - Cost guard (`veo_max_clips`, `veo_cost_cap_usd`, `veo_cost_per_clip_usd`) refuses generation BEFORE making any HTTP request when clip count or estimated cost exceeds caps.
   - Added defaults in `defaults.py`: `DEFAULT_VEO_MAX_CLIPS = 5`, `DEFAULT_VEO_COST_CAP_USD = 5.0`, `DEFAULT_VEO_COST_PER_CLIP_USD = 0.75`, `VEO_POLL_INTERVAL_S = 10`, `VEO_POLL_TIMEOUT_S = 300`.

4. **Updated `agents/video_gen/agent.py`**
   - Engine resolution order:
     1. Run override: `spec.video_engine` (fallback: run-level `video.provider` from `extra.video` / `spec.video` / `spec.yaml`)
     2. Per-user setting: `core.settings.service.get_video_settings()["video_engine"]`
     3. Default: `defaults.DEFAULT_PROVIDER` (`"ai_code"`)
   - Normalizes legacy `"claude_code"` → `"ai_code"` and rejects unknown/removed engine names cleanly.
   - Runs Veo cost guard across all scenes needing generation before `prepare()` or any HTTP call.
   - Writes `"engine"` in `video_gen/clips.json` alongside `"clips"`, plus `"estimated_cost_usd"` (and `"veo_model"`) when running `veo`.

5. **Updated docs, template, and CLI**
   - Updated `agents/video_gen/providers/api_template.py` docstrings for future Runway / Luma / Kling API integrations.
   - Updated `agents/video_gen/run_sample.py` CLI choices to `ai_code`, `claude_code` (alias), `veo`, `placeholder`.
   - Updated `agents/video_gen/README.md` with engines, resolution order, and `clips.json` fields.

6. **Updated tests (`tests/agents/video_gen/`)**
   - Replaced `test_claude_code.py` with `test_ai_code.py` and added verification that `core.llm.complete` is called with `agent="video_gen"` and NO `model=` kwarg.
   - Added `test_veo.py` with mocked `requests`: model list probe, success path, poll timeout, cost cap refusal (max_clips and cost_cap_usd with zero HTTP POSTs), missing API key, and rejection of model not in live list.
   - Updated `test_agent.py`: registry checks (no legacy scraper; has `ai_code`, `veo`, `placeholder`; `claude_code` alias resolves to `AICodeProvider`), engine resolution order, and Veo `estimated_cost_usd` written in `clips.json`.
