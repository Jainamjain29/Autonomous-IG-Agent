# Multi-Agent Architecture — Plan & Parallel Development Rules

> **Read this whole document before working on any agent.**
> This file is the shared contract and rulebook governing parallel development across 5 autonomous agents.

---

## 1. System Purpose & Agent Division of Labor

The video generation pipeline is partitioned into 5 independent, single-responsibility agents:

1. **`content`**: Brainstorms topics, hooks, writes voiceover narration scripts, defines scene visual prompts, captions, and hashtags. Outputs `content/plan.json`.
2. **`video_gen`**: Generates individual raw video clips for each planned scene via selectable engines (`ai_code` default using LLM-authored HTML animations rendered locally with Playwright, `google_video` (Gemini Omni REST API), `api_template` skeleton for Runway/Luma/Kling, and `placeholder` for tests/dry runs). Outputs `video_gen/clips.json`.
3. **`sync_merge`**: Synthesizes speech with neural TTS, calculates sentence/word timestamps with Whisper, cuts clips to exact timing, crops to 9:16 vertical, and renders burnt subtitles. Outputs `sync_merge/output.json`.
4. **`qc`**: Automated quality assurance and compliance (aspect ratio, duration, audio levels, subtitle readability, policy review). Outputs `qc/report.json`. Pipeline halts at `PENDING_APPROVAL`.
5. **`posting`**: Dispatches approved video to social platforms (Instagram Reels, YouTube Shorts) via publishing adapters. Runs only after human approval. Outputs `posting/result.json`.

---

## 2. Strict Parallel Development Rules

To allow 5 agents to be developed simultaneously without collisions, every developer / agent must strictly adhere to these rules:

1. **Strict Directory Boundaries:**
   - When building `agents/<name>/`, edit **ONLY** `agents/<name>/` and `tests/agents/<name>/`.
   - **NEVER** edit files in `core/`, `config/`, root `requirements.txt`, legacy files (`app.py`, `master_loop.py`, `agent_brain.py`, `assembly_line.py`, `ig_service.py`, `database.py`, `tunnel.py`), or `insight/`.
2. **Zero Direct Imports Between Agents:**
   - Agents must **NEVER** import each other (e.g. `import agents.content` inside `agents.video_gen` is strictly forbidden). An automated isolation test enforces this.
3. **Communication Only Via Run Folder Files:**
   - Agents communicate purely through file artifacts in the run folder:
     - Read previous outputs via `self.read_input_json(task, "<earlier_agent>", "<filename>.json")`.
     - Write results via `self.write_output_json(task, "<filename>.json", data)`.
4. **All AI Calls Via `core.llm`:**
   - Never import external LLM SDKs or call third-party AI APIs directly.
   - Use `core.llm.complete(agent="<name>", messages=[...], json_schema={...})`.
5. **Hermetic Offline Testing:**
   - All tests in `tests/agents/<name>/` must pass **offline without network access and without real API keys**, using `core.testing.FakeLLM` or mocks.
6. **Isolated Dependencies:**
   - Add new third-party packages **only** to `agents/<name>/requirements.txt`.
   - Never add dependencies to the root `requirements.txt`.
7. **Protected System Packages (CRITICAL Windows Compatibility):**
   - **NEVER** upgrade `grpcio`, `protobuf`, `google-*`, or `pyarrow`. Pinned versions avoid DLL blocks under Windows AppLocker and Smart App Control.
8. **Git Branch & Commit Discipline:**
   - Work on dedicated feature branches: `agent/<name>`.
   - Exactly **one commit per step/feature**.

---

## 3. Data Contracts & Output Specifications

### 1. `content` Agent
* **Subfolder:** `content/`
* **Output File:** `content/plan.json`
* **JSON Schema:**
```json
{
  "title": "string",
  "topic": "string",
  "hook": "string",
  "script": "string",
  "scenes": [
    {
      "id": 1,
      "narration": "string",
      "visual_prompt": "string",
      "duration_hint_s": 5.0
    }
  ],
  "caption": "string",
  "hashtags": ["#tag1", "#tag2"],
  "platform_text": {
    "instagram": { "caption": "string" },
    "youtube": { "title": "string", "description": "string" }
  }
}
```

### 2. `video_gen` Agent
* **Subfolder:** `video_gen/`
* **Output File:** `video_gen/clips.json`
* **JSON Schema:**
```json
{
  "clips": [
    {
      "scene_id": 1,
      "path": "video_gen/scene_1.mp4",
      "duration_s": 5.0,
      "width": 1080,
      "height": 1920,
      "provider": "luma"
    }
  ]
}
```

### 3. `sync_merge` Agent
* **Subfolder:** `sync_merge/`
* **Output File:** `sync_merge/output.json`
* **JSON Schema:**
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

### 4. `qc` Agent
* **Subfolder:** `qc/`
* **Output File:** `qc/report.json`
* **JSON Schema:**
```json
{
  "passed": true,
  "checks": [
    {
      "name": "aspect_ratio",
      "passed": true,
      "severity": "blocker",
      "detail": "1080x1920 (9:16) verified"
    },
    {
      "name": "audio_levels",
      "passed": true,
      "severity": "warn",
      "detail": "Integrated LUFS -14.2"
    }
  ],
  "ai_review": {
    "enabled": false,
    "model": "gemini-2.5-flash",
    "suggestions": [
      {
        "area": "pacing",
        "suggestion": "Trim opening hook by 0.5s to increase retention."
      }
    ],
    "error": null
  }
}
```

### 5. `posting` Agent
* **Subfolder:** `posting/`
* **Output File:** `posting/result.json`
* **JSON Schema:**
```json
{
  "posts": [
    {
      "platform": "instagram",
      "status": "ok",
      "platform_post_id": "string",
      "permalink": "string",
      "error": null
    }
  ]
}
```

---

## 4. Run Lifecycle & Status Progression

```
[create_run] -> RUNNING
       │
       ▼
 1. content     -> run.json stage "content" = "ok"
       │
       ▼
 2. video_gen   -> run.json stage "video_gen" = "ok" (skipped in video mode)
       │
       ▼
 3. sync_merge  -> run.json stage "sync_merge" = "ok" (skipped in video mode)
       │
       ▼
 4. qc          -> run.json stage "qc" = "ok"
       │
       ▼
 [STOP: PENDING_APPROVAL]
       │
       ▼ (Human reviews video & plan)
 [approve()]    -> status = "APPROVED", writes approval.json
       │
       ▼ (User / schedule triggers publish)
 5. posting     -> run.json stage "posting" = "ok"
       │
       ▼
 [COMPLETED]
```

---

## 5. Testing & Verification Requirements

Run all tests from the repository root:
```bash
python -m unittest discover -s tests -v
```

Before committing any agent step:
1. All agent unit tests in `tests/agents/<name>/` must pass.
2. The core platform tests in `tests/core/` must pass.
3. The existing 296 legacy & insight tests must remain unaffected and pass.

---

## 6. Multi-Agent Decision & Context Log

### QC Agent Decisions & Contract (Merged at `ad56760`)
- **Report Contract**: `qc/report.json = {passed, checks[{name, passed, severity: blocker|warn, detail}], ai_review{enabled, model, suggestions[{area, suggestion}], error}}`.
- **Run Halting**: `passed=false` triggers status `"failed"` and halts the pipeline before human review (`PENDING_APPROVAL`).
- **Critic Behavior**: Advisory only (suggestions for next run, never alters `passed` or check statuses, disabled by default via `settings.ENABLE_AI_CRITIC=False`).
- **Platform Rules & Severities**:
  - **Blockers (Platform Hard Limits)**:
    - Instagram: Duration 3s–15min, File size ≤300 MB, Caption ≤2,200 chars, Hashtags ≤5, Codecs H.264/HEVC, FPS 23–60, Faststart (`moov` atom at front).
    - YouTube Shorts: Duration ≤180s (3 min), Title 1–100 chars, Description ≤5,000 chars.
    - Strictest selected platform rules win.
  - **Warnings (Target / Editorial Goals)**: Target duration 15–90s, Target hashtags ≥3, Hook first line ≤125 chars.
  - **Existing-Video Mode (`spec.mode == "video"`)**: Narration and scene timing coverage checks skipped (`passed=True`); subtitle missing/corrupt demoted to `severity="warn"`; faststart missing demoted to `severity="warn"`.

### Open Items & Cross-Agent Directives
1. **QC Critic Live Verification (`config/agents.yaml`)**:
   - Backup `gemini-2.5-flash-lite` returns 404 (Google API recommends `gemini-3.5-flash-lite`); primary model also failed in live test run. Critic is advisory and unblocked for now, but live model calls must be tested and proven during pipeline wiring.
2. **Sync & Merge Directive**:
   - Sync & Merge **must** encode the final video with `-movflags +faststart` so that normal-mode QC passes without faststart blocker failures.
3. **Posting & Approval Screen Contract**:
   - Approval UI and Posting agent must parse `ai_review.suggestions` as an array of structured objects (`[{"area": str, "suggestion": str}]`), not as a plain string.

### Video Generation Engines (`agents/video_gen`)
- **`ai_code` (default; alias `"claude_code"` kept for old runs):** LLM writes an HTML animation rendered locally via Playwright. Uses whatever model AI Settings configures for `video_gen` (no model hard-coded).
- **`google_video`:** Gemini Omni Interactions REST API (`POST /v1beta/interactions` with `x-goog-api-key` header, never in URLs). Default model `gemini-omni-1.2-flash` (per Google's live docs, `gemini-omni-1.1-flash` is deprecated and routes to `1.2-flash`); editable and checked against the live `/v1beta/models` list. Supports inline base64 `"data"` and Files API `"uri"` polling (`GET /v1beta/files/{id}` until `ACTIVE`). Supports optional character reference image input as multimodal `input` list (`image` + `text`). Duration rounded UP (`math.ceil`) and clamped to 3–10s. Pre-flight + running cost guard (`max_clips=8`, `cost_per_second_usd=0.07` at 720p, `cost_cap_usd=5.0`, request timeout `600s`). Persistent spend tracking in `video_gen/spend.json` counts accepted, failed-after-accept, timed-out, and connection-dropped requests. Retries at most once on 429/5xx only; never retries after timeout. `ENGINE_RETRIES["google_video"] = 0`. Estimated cost and spent USD written to `video_gen/clips.json`.
- **`api_template`:** Documented skeleton for Runway / Luma / Kling later (no implementation).
- **`placeholder`:** Tests and dry runs only.
- **Engine resolution order:** `RunSpec.video_engine` (run override) > per-user setting in `core/settings` > default (`"ai_code"`).
- **Legacy removal:** The legacy browser-based VideoFX scraper and `setup_browser.bat` have been removed.

### Core Lifecycle, Env Loader & Dashboard (Prompt 2)
- **Central `.env` Loader (`core/env.py`):** Loads `<project_root>/.env` once without overriding existing env vars, from any working directory. Opt-out via `IG_AGENT_DISABLE_DOTENV=1` (set in `tests/__init__.py`).
- **Safe Pipeline Lifecycle (`core/pipeline.py`, `core/runfolder.py`):**
  - `create_run` (status `CREATED`) split from `execute_run` and `resume_run` (restarts from first non-`ok`/`skipped` stage reusing finished outputs).
  - Atomic `run.json` writes (temp file + `os.replace`) with worker PID & heartbeat; dead `RUNNING` workers report as `INTERRUPTED`.
  - `approve()` stores SHA-256 digests of `content/plan.json` and the final video in `approval.json`; `publish()` refuses if either changed or went missing.
  - `reject(run_id, reason)` sets `REJECTED` (cannot be published).
  - `publish(run_id, dry_run=False, confirm_retry_publishing=False)` returns to `APPROVED` on dry run (logs `dry_run` event) or when all platforms are skipped; sets `COMPLETED` only when ≥1 platform is `"published"` and 0 failed; refuses `REJECTED`, `COMPLETED`, and unconfirmed stuck `PUBLISHING` runs.
  - CLI: `python -m core.pipeline new [--video-engine] | execute | resume | approve | reject | publish [--dry-run] [--confirm-retry-publishing] | status | list`.
- **Model Checker (`python -m core.llm.check_models`):** Read-only check verifying each primary/backup Gemini model in `config/agents.yaml` against `/v1beta/models` (header auth, never prints key).
- **Dashboard (`dashboard/app.py`, `start.bat`):** Unified Streamlit 1.32.0 app bound to `localhost` with pages **New Run** (4 modes, UUID uploads, `google_video` max-cost preview, background subprocess worker), **Runs & Approval** (12-hour IST timestamps, plain-language errors, video preview, pre-approval edits that re-run QC and invalidate prior approval, structured `ai_review.suggestions`, two-step publish confirmation), and **AI Settings** (embeds `dashboard/ai_settings.py` untouched).
- **Discovery Guard (`tests/core/test_discovery_guard.py`):** `tests/core/__init__.py` added and duplicate `tests/test_core_*.py` wrappers removed so every file in `tests/core/` runs exactly once.
- **End-to-End Integration Suite (`tests/integration/test_e2e_pipeline.py`):** Runs all 5 real agents offline with `FakeLLM`, `placeholder`, audible fake voice, fake transcriber, and fake IG adapter.

