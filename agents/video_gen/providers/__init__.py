"""Providers package for Video Generation engines."""
from agents.video_gen.providers.base import (
    Capabilities,
    CharacterModel,
    ClipInfo,
    VideoProvider,
    get_provider,
    list_providers,
    register_alias,
    register_provider,
    resolve_provider_name,
)

# Import canonical engine implementations to register them in the registry
import agents.video_gen.providers.ai_code
import agents.video_gen.providers.google_video
import agents.video_gen.providers.placeholder
from agents.video_gen.providers.google_video import list_google_video_models

# Keep backwards-compatible aliases for older runs/settings
register_alias("claude_code", "ai_code")
register_alias("veo", "google_video")

__all__ = [
    "Capabilities",
    "CharacterModel",
    "ClipInfo",
    "VideoProvider",
    "get_provider",
    "list_google_video_models",
    "list_providers",
    "register_alias",
    "register_provider",
    "resolve_provider_name",
]
