"""Default constants and settings for Video Generation Agent."""

DEFAULT_PROVIDER = "ai_code"
DEFAULT_WIDTH = 1080
DEFAULT_HEIGHT = 1920
DEFAULT_FPS = 30

MIN_CLIP_DURATION_S = 2.0
MAX_CLIP_DURATION_S = 15.0
DEFAULT_CLIP_DURATION_S = 5.0

# Per-engine retry budget:
# ai_code retries once internally with error feedback, so agent gives 1 extra attempt.
# veo and placeholder get 2 retries.
ENGINE_RETRIES = {
    "ai_code": 1,
    "claude_code": 1,
    "veo": 2,
    "placeholder": 2,
}
MAX_SCENE_RETRIES = 2  # Fallback default

# Watchdog timeout per scene in seconds (wall-clock limit)
RENDER_TIMEOUT_S = 300

# Veo engine defaults (direct Gemini REST API)
DEFAULT_VEO_MAX_CLIPS = 5
DEFAULT_VEO_COST_CAP_USD = 5.0
DEFAULT_VEO_COST_PER_CLIP_USD = 0.75
VEO_POLL_INTERVAL_S = 10
VEO_POLL_TIMEOUT_S = 300
