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
import agents.video_gen.providers.placeholder
import agents.video_gen.providers.veo
from agents.video_gen.providers.veo import list_veo_models

# Keep backwards-compatible alias for older runs referencing "claude_code"
register_alias("claude_code", "ai_code")

__all__ = [
    "Capabilities",
    "CharacterModel",
    "ClipInfo",
    "VideoProvider",
    "get_provider",
    "list_providers",
    "list_veo_models",
    "register_alias",
    "register_provider",
    "resolve_provider_name",
]
