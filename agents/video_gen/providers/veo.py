"""Veo video generation engine using direct Gemini REST API calls via requests."""
from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import requests

from agents.video_gen.defaults import (
    DEFAULT_VEO_COST_CAP_USD,
    DEFAULT_VEO_COST_PER_CLIP_USD,
    DEFAULT_VEO_MAX_CLIPS,
    VEO_POLL_INTERVAL_S,
    VEO_POLL_TIMEOUT_S,
)
from agents.video_gen.probe import probe_video
from agents.video_gen.providers.base import (
    Capabilities,
    CharacterModel,
    ClipInfo,
    VideoProvider,
    register_provider,
)

GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta"


def _redact_key(text: str, api_key: Optional[str]) -> str:
    """Redact API key from any string before raising or returning errors."""
    if not text:
        return ""
    out = str(text)
    if api_key and len(api_key) >= 4:
        out = out.replace(api_key, "***REDACTED***")
    return out


def _resolve_gemini_api_key(explicit_key: Optional[str] = None) -> str:
    """Resolve GEMINI_API_KEY from explicit value, AI Settings store, or environment."""
    if explicit_key and explicit_key.strip():
        return explicit_key.strip()

    key: Optional[str] = None
    try:
        from core.settings.service import resolve_api_key

        key = resolve_api_key("GEMINI_API_KEY")
    except Exception:
        key = None

    if not key:
        env_val = os.getenv("GEMINI_API_KEY")
        if env_val and env_val.strip():
            key = env_val.strip()

    if not key:
        raise ValueError("GEMINI_API_KEY is missing. Configure it in AI Settings or .env")

    return key


def _load_video_settings() -> Dict[str, Any]:
    """Load effective video settings from core.settings.service when available."""
    try:
        from core.settings.service import get_video_settings

        settings = get_video_settings()
        return settings if isinstance(settings, dict) else {}
    except Exception:
        return {}


def _strip_model_prefix(model_name: str) -> str:
    """Remove leading 'models/' prefix from a Gemini model identifier."""
    clean = model_name.strip()
    if clean.startswith("models/"):
        return clean[len("models/"):]
    return clean


def list_veo_models(api_key: Optional[str] = None, timeout_s: int = 30) -> List[str]:
    """Query Gemini REST API for available Veo models and return stripped model names."""
    resolved_key = _resolve_gemini_api_key(api_key)
    url = f"{GEMINI_API_BASE}/models"

    try:
        resp = requests.get(url, params={"key": resolved_key}, timeout=timeout_s)
    except Exception as exc:
        raise RuntimeError(
            f"Failed to list Veo models from Gemini API: {_redact_key(str(exc), resolved_key)}"
        ) from exc

    if resp.status_code >= 400:
        raise RuntimeError(
            f"Gemini models list failed (HTTP {resp.status_code}): "
            f"{_redact_key(resp.text, resolved_key)}"
        )

    payload = resp.json() or {}
    raw_models = payload.get("models", [])
    if not isinstance(raw_models, list):
        return []

    seen = set()
    veo_models: List[str] = []
    for entry in raw_models:
        if not isinstance(entry, dict):
            continue
        raw_name = str(entry.get("name", "")).strip()
        if not raw_name:
            continue
        stripped = _strip_model_prefix(raw_name)
        if "veo" in stripped.lower() and stripped not in seen:
            seen.add(stripped)
            veo_models.append(stripped)

    return veo_models


def check_veo_cost_cap(
    clip_count: int,
    max_clips: int = DEFAULT_VEO_MAX_CLIPS,
    cost_cap_usd: float = DEFAULT_VEO_COST_CAP_USD,
    cost_per_clip_usd: float = DEFAULT_VEO_COST_PER_CLIP_USD,
) -> float:
    """Validate planned clip count and estimated cost against configured caps.

    Returns estimated cost in USD if within limits; raises ValueError otherwise.
    """
    if clip_count < 0:
        raise ValueError(f"Invalid clip count for Veo cost guard: {clip_count}")
    estimated_cost = round(clip_count * float(cost_per_clip_usd), 4)

    if clip_count > int(max_clips):
        raise ValueError(
            f"Veo cost guard refused generation: {clip_count} clips exceeds "
            f"max_clips limit of {int(max_clips)} "
            f"(estimated cost ${estimated_cost:.2f}, cap ${float(cost_cap_usd):.2f})."
        )

    if estimated_cost > float(cost_cap_usd):
        raise ValueError(
            f"Veo cost guard refused generation: {clip_count} clips x "
            f"${float(cost_per_clip_usd):.2f} = ${estimated_cost:.2f} exceeds "
            f"cost_cap_usd of ${float(cost_cap_usd):.2f} "
            f"(max_clips limit {int(max_clips)})."
        )

    return estimated_cost


def _maybe_append_api_key(url: str, api_key: str) -> str:
    """Append key query parameter only for unsigned Google API host URLs."""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    is_google_api_host = host == "generativelanguage.googleapis.com" or host.endswith(".googleapis.com")
    if not is_google_api_host:
        return url

    query_items = parse_qsl(parsed.query, keep_blank_values=True)
    existing_keys = {k.lower() for k, _ in query_items}
    signed_markers = {"key", "signature", "x-goog-signature", "googleaccessid", "token"}
    if existing_keys.intersection(signed_markers):
        return url

    query_items.append(("key", api_key))
    new_query = urlencode(query_items)
    return urlunparse(parsed._replace(query=new_query))


class VeoProvider(VideoProvider):
    """Generates video clips via Gemini Veo long-running REST operations."""

    def __init__(
        self,
        veo_model: Optional[str] = None,
        max_clips: Optional[int] = None,
        cost_cap_usd: Optional[float] = None,
        cost_per_clip_usd: Optional[float] = None,
        poll_interval_s: float = VEO_POLL_INTERVAL_S,
        poll_timeout_s: float = VEO_POLL_TIMEOUT_S,
        request_timeout_s: float = 60.0,
    ):
        super().__init__(
            name="veo",
            capabilities=Capabilities(
                supports_9x16=True,
                supports_reference_image=False,
                native_clip_s=5.0,
                max_clip_s=8.0,
            ),
        )
        self._explicit_model = veo_model is not None
        self._explicit_max_clips = max_clips is not None
        self._explicit_cost_cap = cost_cap_usd is not None
        self._explicit_cost_per_clip = cost_per_clip_usd is not None

        self.veo_model: Optional[str] = (
            _strip_model_prefix(veo_model) if isinstance(veo_model, str) and veo_model.strip() else None
        )
        self.resolved_model: Optional[str] = None
        self.max_clips: int = int(DEFAULT_VEO_MAX_CLIPS if max_clips is None else max_clips)
        self.cost_cap_usd: float = float(DEFAULT_VEO_COST_CAP_USD if cost_cap_usd is None else cost_cap_usd)
        self.cost_per_clip_usd: float = float(
            DEFAULT_VEO_COST_PER_CLIP_USD if cost_per_clip_usd is None else cost_per_clip_usd
        )
        self.poll_interval_s: float = float(poll_interval_s)
        self.poll_timeout_s: float = float(poll_timeout_s)
        self.request_timeout_s: float = float(request_timeout_s)

        self.api_key: Optional[str] = None
        self.clips_generated: int = 0
        self.estimated_cost_usd: float = 0.0

    def apply_settings(self, settings: Dict[str, Any], override_explicit: bool = False) -> None:
        """Apply Veo configuration dictionary (from AI Settings or run overrides)."""
        if not isinstance(settings, dict):
            return

        if (override_explicit or not self._explicit_model) and "veo_model" in settings:
            raw_model = settings.get("veo_model")
            if isinstance(raw_model, str) and raw_model.strip():
                self.veo_model = _strip_model_prefix(raw_model)
            else:
                self.veo_model = None

        if (override_explicit or not self._explicit_max_clips) and settings.get("veo_max_clips") is not None:
            self.max_clips = int(settings["veo_max_clips"])

        if (override_explicit or not self._explicit_cost_cap) and settings.get("veo_cost_cap_usd") is not None:
            self.cost_cap_usd = float(settings["veo_cost_cap_usd"])

        if (
            (override_explicit or not self._explicit_cost_per_clip)
            and settings.get("veo_cost_per_clip_usd") is not None
        ):
            self.cost_per_clip_usd = float(settings["veo_cost_per_clip_usd"])

    def check_cost_guard(self, planned_clip_count: int) -> float:
        """Refuse generation before any HTTP request if clip count or estimated cost exceeds caps."""
        estimated = check_veo_cost_cap(
            clip_count=planned_clip_count,
            max_clips=self.max_clips,
            cost_cap_usd=self.cost_cap_usd,
            cost_per_clip_usd=self.cost_per_clip_usd,
        )
        self.estimated_cost_usd = estimated
        return estimated

    def get_cost_metadata(self, clip_count: Optional[int] = None) -> Dict[str, Any]:
        """Return cost and engine metadata for clips.json reporting."""
        count = self.clips_generated if clip_count is None else clip_count
        return {
            "engine": self.name,
            "veo_model": self.resolved_model or self.veo_model,
            "estimated_cost_usd": round(count * self.cost_per_clip_usd, 4),
            "cost_per_clip_usd": self.cost_per_clip_usd,
            "max_clips": self.max_clips,
            "cost_cap_usd": self.cost_cap_usd,
        }

    def _resolve_model(self) -> str:
        """Probe available Veo models from Gemini API and validate configured model."""
        assert self.api_key is not None
        available = list_veo_models(
            api_key=self.api_key,
            timeout_s=int(min(self.request_timeout_s, 30)),
        )
        if not available:
            raise RuntimeError("No Veo models are available for the configured GEMINI_API_KEY.")

        if self.veo_model:
            configured = _strip_model_prefix(self.veo_model)
            if configured not in available:
                avail_str = ", ".join(available)
                raise ValueError(
                    f"Configured Veo model '{configured}' is not available. "
                    f"Available Veo models: [{avail_str}]"
                )
            self.resolved_model = configured
            return configured

        # Never hard-code a Veo model name: pick from the live model list returned by the API.
        self.resolved_model = available[0]
        return self.resolved_model

    def prepare(self, run_ctx: Dict[str, Any], character: CharacterModel) -> None:
        """Load settings, enforce optional planned cost cap, resolve API key, and validate model."""
        _ = character
        if isinstance(run_ctx, dict) and isinstance(run_ctx.get("video_settings"), dict):
            self.apply_settings(run_ctx["video_settings"])
        else:
            stored_settings = _load_video_settings()
            if stored_settings:
                self.apply_settings(stored_settings)

        # Fail before any HTTP calls if planned_clips violates cost guard
        if isinstance(run_ctx, dict) and run_ctx.get("planned_clips") is not None:
            self.check_cost_guard(int(run_ctx["planned_clips"]))

        self.api_key = _resolve_gemini_api_key()
        self._resolve_model()

    def generate(
        self,
        scene: Dict[str, Any],
        character: CharacterModel,
        out_path: Path,
        target: Optional[Dict[str, Any]] = None,
    ) -> ClipInfo:
        """Start Veo long-running generation, poll until complete, download, and probe."""
        target = target or {}
        scene_id = scene.get("id", 1)

        if not self.api_key:
            self.api_key = _resolve_gemini_api_key()
        if not self.resolved_model:
            self._resolve_model()

        # Refuse BEFORE making any HTTP POST call if this clip would exceed caps
        self.check_cost_guard(self.clips_generated + 1)

        prompt_parts: List[str] = []
        if character and character.locked_block:
            prompt_parts.append(character.locked_block)
        visual_prompt = str(scene.get("visual_prompt", "")).strip()
        if visual_prompt:
            prompt_parts.append(f"Scene: {visual_prompt}")
        prompt = "\n\n".join(prompt_parts) or str(scene.get("narration", "")).strip()

        raw_dur = target.get("duration_s", scene.get("duration_hint_s"))
        duration_seconds: Optional[int] = None
        if raw_dur is not None:
            try:
                val = float(raw_dur)
                if val > 0:
                    duration_seconds = int(round(max(4.0, min(8.0, val))))
            except (TypeError, ValueError):
                duration_seconds = None

        operation_name = self._start_operation(prompt=prompt, duration_seconds=duration_seconds)
        video_uri = self._poll_operation(operation_name=operation_name)

        out_path = Path(out_path)
        self._download_clip(video_uri=video_uri, dest_path=out_path)

        # Always probe actual video file on disk; never trust API metadata
        probed_dur, probed_w, probed_h = probe_video(out_path)

        self.clips_generated += 1
        self.estimated_cost_usd = round(self.clips_generated * self.cost_per_clip_usd, 4)

        return ClipInfo(
            scene_id=scene_id,
            path=str(out_path),
            duration_s=probed_dur,
            width=probed_w,
            height=probed_h,
            provider=self.name,
        )

    def _start_operation(self, prompt: str, duration_seconds: Optional[int] = None) -> str:
        """POST predictLongRunning to start Veo generation and return operation name."""
        assert self.api_key is not None and self.resolved_model is not None
        url = f"{GEMINI_API_BASE}/models/{self.resolved_model}:predictLongRunning"
        parameters: Dict[str, Any] = {"aspectRatio": "9:16"}
        if duration_seconds is not None:
            parameters["durationSeconds"] = duration_seconds

        payload = {
            "instances": [{"prompt": prompt}],
            "parameters": parameters,
        }

        try:
            resp = requests.post(
                url,
                params={"key": self.api_key},
                json=payload,
                timeout=self.request_timeout_s,
            )
        except Exception as exc:
            raise RuntimeError(
                f"Veo generation request failed: {_redact_key(str(exc), self.api_key)}"
            ) from exc

        if resp.status_code >= 400:
            raise RuntimeError(
                f"Veo generation start failed (HTTP {resp.status_code}): "
                f"{_redact_key(resp.text, self.api_key)}"
            )

        data = resp.json() or {}
        if data.get("error"):
            raise RuntimeError(
                f"Veo generation start error: {_redact_key(str(data['error']), self.api_key)}"
            )

        operation_name = str(data.get("name", "")).strip()
        if not operation_name:
            raise RuntimeError("Veo API response did not include an operation name.")
        return operation_name

    def _extract_video_uri(self, operation_data: Dict[str, Any]) -> str:
        """Extract generated video URI from known Gemini Veo operation response shapes."""
        response = operation_data.get("response") or {}
        if not isinstance(response, dict):
            raise RuntimeError("Veo operation completed with invalid response payload.")

        # Shape 1: response.generateVideoResponse.generatedSamples[0].video.uri
        gen_resp = response.get("generateVideoResponse") or {}
        if isinstance(gen_resp, dict):
            samples = gen_resp.get("generatedSamples") or []
            if samples and isinstance(samples[0], dict):
                video_obj = samples[0].get("video") or {}
                if isinstance(video_obj, dict) and video_obj.get("uri"):
                    return str(video_obj["uri"])

        # Shape 2: response.generatedVideos[0].video.uri
        gen_videos = response.get("generatedVideos") or []
        if gen_videos and isinstance(gen_videos[0], dict):
            video_obj = gen_videos[0].get("video") or {}
            if isinstance(video_obj, dict) and video_obj.get("uri"):
                return str(video_obj["uri"])

        # Shape 3: response.videos[0].uri
        videos = response.get("videos") or []
        if videos and isinstance(videos[0], dict) and videos[0].get("uri"):
            return str(videos[0]["uri"])

        raise RuntimeError("Veo operation completed without a generated video URI.")

    def _poll_operation(self, operation_name: str) -> str:
        """Poll a Veo long-running operation until done or poll_timeout_s expires."""
        assert self.api_key is not None
        clean_op = operation_name.lstrip("/")
        url = f"{GEMINI_API_BASE}/{clean_op}"
        deadline = time.monotonic() + self.poll_timeout_s

        while True:
            try:
                resp = requests.get(
                    url,
                    params={"key": self.api_key},
                    timeout=self.request_timeout_s,
                )
            except Exception as exc:
                raise RuntimeError(
                    f"Veo operation poll failed: {_redact_key(str(exc), self.api_key)}"
                ) from exc

            if resp.status_code >= 400:
                raise RuntimeError(
                    f"Veo operation poll failed (HTTP {resp.status_code}): "
                    f"{_redact_key(resp.text, self.api_key)}"
                )

            data = resp.json() or {}
            if data.get("done"):
                if data.get("error"):
                    raise RuntimeError(
                        f"Veo generation failed: {_redact_key(str(data['error']), self.api_key)}"
                    )
                return self._extract_video_uri(data)

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(
                    f"Veo generation timed out after {self.poll_timeout_s}s for operation {operation_name}"
                )
            time.sleep(min(self.poll_interval_s, remaining))

    def _download_clip(self, video_uri: str, dest_path: Path) -> None:
        """Download clip bytes from Veo response URI without logging the API key."""
        assert self.api_key is not None
        download_url = _maybe_append_api_key(video_uri, self.api_key)

        try:
            resp = requests.get(download_url, timeout=self.request_timeout_s)
        except Exception as exc:
            raise RuntimeError(
                f"Failed to download Veo clip: {_redact_key(str(exc), self.api_key)}"
            ) from exc

        if resp.status_code >= 400:
            raise RuntimeError(
                f"Failed to download Veo clip (HTTP {resp.status_code}): "
                f"{_redact_key(resp.text, self.api_key)}"
            )

        dest_path.parent.mkdir(parents=True, exist_ok=True)
        dest_path.write_bytes(resp.content)


# Register engine
register_provider("veo", VeoProvider)
