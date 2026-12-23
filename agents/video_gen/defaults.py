"""Default constants and settings for Video Generation Agent."""
from __future__ import annotations

import math
import re
from typing import Any

DEFAULT_PROVIDER = "ai_code"
DEFAULT_WIDTH = 1080
DEFAULT_HEIGHT = 1920
DEFAULT_FPS = 30

MIN_CLIP_DURATION_S = 2.0
MAX_CLIP_DURATION_S = 15.0
DEFAULT_CLIP_DURATION_S = 5.0

# Per-engine retry budget:
# ai_code retries once internally with error feedback, so agent gives 1 extra attempt.
# google_video handles at most one retry internally (ONLY on 429/5xx, NEVER on timeout),
# so the outer agent loop MUST NOT retry google_video requests.
ENGINE_RETRIES = {
    "ai_code": 1,
    "claude_code": 1,
    "google_video": 0,
    "placeholder": 2,
}
MAX_SCENE_RETRIES = 2  # Fallback default

# Watchdog timeout per scene in seconds (wall-clock limit)
RENDER_TIMEOUT_S = 300

# Google Video (Gemini Omni Interactions API) defaults
# Note: Google deprecated gemini-omni-1.1-flash and routes it to gemini-omni-1.2-flash
# (https://ai.google.dev/gemini-api/docs/omni).
DEFAULT_GOOGLE_VIDEO_MODEL = "gemini-omni-1.2-flash"
DEFAULT_GOOGLE_VIDEO_RESOLUTION = "720p"
VALID_GOOGLE_VIDEO_RESOLUTIONS = ("360p", "720p", "1080p", "4k")
DEFAULT_GOOGLE_VIDEO_COST_PER_SECOND_USD = 0.07  # 720p rate
DEFAULT_GOOGLE_VIDEO_MAX_CLIPS = 8
DEFAULT_GOOGLE_VIDEO_COST_CAP_USD = 5.0
GOOGLE_VIDEO_MIN_DURATION_S = 3
GOOGLE_VIDEO_MAX_DURATION_S = 10
GOOGLE_VIDEO_DEFAULT_DURATION_S = 5
GOOGLE_VIDEO_POLL_INTERVAL_S = 5
GOOGLE_VIDEO_POLL_TIMEOUT_S = 300
GOOGLE_VIDEO_REQUEST_TIMEOUT_S = 600
GOOGLE_VIDEO_MAX_ATTEMPTS_PER_SCENE = 2


def estimate_ai_code_duration_s(narration: str) -> float:
    """Estimate clip duration for ai_code from narration word count.

    Falls back to DEFAULT_CLIP_DURATION_S (5.0) when narration is empty.
    Clamps non-empty estimates to [3.0, 15.0] seconds.
    """
    words = len(re.findall(r"\S+", narration or ""))
    if words == 0:
        return DEFAULT_CLIP_DURATION_S
    return max(3.0, min(15.0, round(words * 0.5 + 0.7, 2)))


def clamp_scene_duration_s(duration_hint_s: Any) -> int:
    """Round UP a scene duration hint to a whole second and clamp to [3, 10].

    Returns GOOGLE_VIDEO_DEFAULT_DURATION_S (5) when missing, non-numeric,
    non-finite, boolean, or non-positive.
    """
    if duration_hint_s is None or isinstance(duration_hint_s, bool):
        return GOOGLE_VIDEO_DEFAULT_DURATION_S
    try:
        val = float(duration_hint_s)
    except (TypeError, ValueError):
        return GOOGLE_VIDEO_DEFAULT_DURATION_S
    if not math.isfinite(val) or val <= 0:
        return GOOGLE_VIDEO_DEFAULT_DURATION_S
    return int(max(GOOGLE_VIDEO_MIN_DURATION_S, min(GOOGLE_VIDEO_MAX_DURATION_S, math.ceil(val))))
