"""Google Video (Gemini Omni) generation engine using the Interactions REST API via requests.

Note: Google deprecated ``gemini-omni-1.1-flash`` and routes requests to
``gemini-omni-1.2-flash`` at 1.2 Flash rates (https://ai.google.dev/gemini-api/docs/omni).
The default model is ``gemini-omni-1.2-flash`` and remains user-configurable.
"""
from __future__ import annotations

import base64
import json
import logging
import math
import mimetypes
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union
from urllib.parse import urlparse, urlunparse

import requests

from core.contracts import CharacterModel as SpecCharacterModel
from agents.video_gen.defaults import (
    DEFAULT_GOOGLE_VIDEO_COST_CAP_USD,
    DEFAULT_GOOGLE_VIDEO_COST_PER_SECOND_USD,
    DEFAULT_GOOGLE_VIDEO_MAX_CLIPS,
    DEFAULT_GOOGLE_VIDEO_MODEL,
    DEFAULT_GOOGLE_VIDEO_RESOLUTION,
    GOOGLE_VIDEO_DEFAULT_DURATION_S,
    GOOGLE_VIDEO_MAX_ATTEMPTS_PER_SCENE,
    GOOGLE_VIDEO_MAX_DURATION_S,
    GOOGLE_VIDEO_MIN_DURATION_S,
    GOOGLE_VIDEO_POLL_INTERVAL_S,
    GOOGLE_VIDEO_POLL_TIMEOUT_S,
    GOOGLE_VIDEO_REQUEST_TIMEOUT_S,
    VALID_GOOGLE_VIDEO_RESOLUTIONS,
    clamp_scene_duration_s,
)
from agents.video_gen.probe import probe_video
from agents.video_gen.providers.base import (
    Capabilities,
    CharacterModel,
    ClipInfo,
    VideoProvider,
    register_provider,
)

logger = logging.getLogger(__name__)

GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta"
GEMINI_API_HOST = "generativelanguage.googleapis.com"
_COST_EPSILON = 1e-9

# Gemini Omni 1.2 Flash reference image limits (https://aistudio.google.com/docs/omni)
GOOGLE_VIDEO_MAX_CHARACTERS_PER_REQUEST = 2
GOOGLE_VIDEO_MAX_IMAGES_PER_CHARACTER = 3
GOOGLE_VIDEO_MAX_TOTAL_IMAGES = 6


def _redact_key(text: str, api_key: Optional[str]) -> str:
    """Redact API key from any string before raising or logging errors."""
    if not text:
        return ""
    out = str(text)
    if api_key and len(api_key) >= 4:
        out = out.replace(api_key, "***REDACTED***")
    return out


def _resolve_gemini_api_key(
    explicit_key: Optional[str] = None,
    user_id: str = "local",
) -> str:
    """Resolve GEMINI_API_KEY from explicit value, per-user AI Settings, or (local only) env."""
    if explicit_key and explicit_key.strip():
        return explicit_key.strip()

    effective_user_id = (user_id or "").strip() or "local"

    key: Optional[str] = None
    try:
        from core.settings.service import resolve_api_key

        key = resolve_api_key("GEMINI_API_KEY", user_id=effective_user_id)
    except Exception:
        key = None

    if not key and effective_user_id == "local":
        env_val = os.getenv("GEMINI_API_KEY")
        if env_val and env_val.strip():
            key = env_val.strip()

    if not key:
        if effective_user_id != "local":
            raise ValueError("Add your Gemini key in AI Settings")
        raise ValueError("GEMINI_API_KEY is missing. Configure it in AI Settings or .env")

    return key


def _load_video_settings(user_id: str = "local") -> Dict[str, Any]:
    """Load effective video settings for user_id from core.settings.service when available."""
    effective_user_id = (user_id or "").strip() or "local"
    try:
        from core.settings.service import get_video_settings

        settings = get_video_settings(user_id=effective_user_id)
        return settings if isinstance(settings, dict) else {}
    except Exception:
        return {}


def _strip_model_prefix(model_name: str) -> str:
    """Remove leading 'models/' prefix from a Gemini model identifier."""
    clean = model_name.strip()
    if clean.startswith("models/"):
        return clean[len("models/"):]
    return clean


def _extract_file_id(video_uri: str) -> str:
    """Extract FILE_ID from a Gemini Files API URI (stripping :download and query string)."""
    parsed = urlparse(video_uri.strip())
    path = parsed.path or ""
    if ":download" in path:
        path = path.split(":download", 1)[0]
    path = path.rstrip("/")
    if "/files/" in path:
        file_id = path.split("/files/", 1)[1].split("/", 1)[0].strip()
    else:
        file_id = path.rsplit("/", 1)[-1].strip()
    if not file_id:
        raise RuntimeError(f"Could not extract Gemini file ID from video URI: {video_uri}")
    return file_id


def _normalize_download_url(video_uri: str) -> str:
    """Ensure Google Files API download URIs end with :download?alt=media."""
    parsed = urlparse(video_uri.strip())
    host = (parsed.hostname or "").lower()
    if host != GEMINI_API_HOST:
        return video_uri.strip()

    path = parsed.path
    query = parsed.query
    if ":download" not in path:
        path = path.rstrip("/") + ":download"
    if "alt=media" not in query:
        query = f"{query}&alt=media" if query else "alt=media"
    return urlunparse(parsed._replace(path=path, query=query))


def _parse_file_state(data: Dict[str, Any]) -> str:
    """Extract uppercase file processing state from string or dict response shapes."""
    raw_state = data.get("state")
    if isinstance(raw_state, dict):
        return str(raw_state.get("name", "")).strip().upper()
    if isinstance(raw_state, str):
        return raw_state.strip().upper()
    return ""


def _parse_interaction_video(payload: Dict[str, Any]) -> Dict[str, str]:
    """Extract video content item ('data' or 'uri') from an Interactions API response."""
    steps = payload.get("steps")
    if not isinstance(steps, list):
        raise RuntimeError("Gemini Omni response did not include a 'steps' list.")

    for step in steps:
        if not isinstance(step, dict) or step.get("type") != "model_output":
            continue
        content = step.get("content")
        if not isinstance(content, list):
            continue
        for item in content:
            if not isinstance(item, dict) or item.get("type") != "video":
                continue
            if item.get("data"):
                return {"data": str(item["data"])}
            if item.get("uri"):
                return {"uri": str(item["uri"])}

    raise RuntimeError(
        "Gemini Omni response did not contain a video output item with 'data' or 'uri'."
    )


def list_google_video_models(
    api_key: Optional[str] = None,
    timeout_s: int = 30,
    user_id: str = "local",
) -> List[str]:
    """Query Gemini REST API for available Gemini Omni models (supports nextPageToken)."""
    resolved_key = _resolve_gemini_api_key(api_key, user_id=user_id)
    url = f"{GEMINI_API_BASE}/models"
    headers = {"x-goog-api-key": resolved_key}

    seen_models = set()
    seen_tokens = set()
    omni_models: List[str] = []
    page_token: Optional[str] = None

    while True:
        params: Dict[str, str] = {}
        if page_token:
            params["pageToken"] = page_token
        try:
            resp = requests.get(
                url,
                headers=headers,
                params=params or None,
                timeout=timeout_s,
            )
        except Exception as exc:
            raise RuntimeError(
                f"Failed to list Gemini Omni models from Gemini API: "
                f"{_redact_key(str(exc), resolved_key)}"
            ) from exc

        if resp.status_code >= 400:
            raise RuntimeError(
                f"Gemini models list failed (HTTP {resp.status_code}): "
                f"{_redact_key(resp.text, resolved_key)}"
            )

        payload = resp.json() or {}
        raw_models = payload.get("models", [])
        if isinstance(raw_models, list):
            for entry in raw_models:
                if not isinstance(entry, dict):
                    continue
                raw_name = str(entry.get("name", "")).strip()
                if not raw_name:
                    continue
                stripped = _strip_model_prefix(raw_name)
                if "omni" in stripped.lower() and stripped not in seen_models:
                    seen_models.add(stripped)
                    omni_models.append(stripped)

        next_token = payload.get("nextPageToken")
        if not next_token or not isinstance(next_token, str):
            break
        if next_token in seen_tokens:
            break
        seen_tokens.add(next_token)
        page_token = next_token

    return omni_models


def _resolve_character_image_path(character: Optional[CharacterModel]) -> Optional[Path]:
    """Return existing local path for character reference image, if provided."""
    if character is None:
        return None
    raw_path = getattr(character, "image_path", None) or getattr(character, "reference_image", None)
    if not raw_path:
        return None
    candidate = Path(str(raw_path).strip())
    return candidate if candidate.is_file() else None


def _build_interaction_input(prompt: str, character: Optional[CharacterModel]) -> Any:
    """Build Gemini Omni Interactions API 'input' payload (list when reference image exists)."""
    image_path = _resolve_character_image_path(character)
    if image_path is None:
        return prompt
    mime_type, _ = mimetypes.guess_type(str(image_path))
    if not mime_type:
        mime_type = "image/png"
    image_b64 = base64.b64encode(image_path.read_bytes()).decode("ascii")
    return [
        {"type": "image", "data": image_b64, "mime_type": mime_type},
        {"type": "text", "text": prompt},
    ]


def _parse_spec_characters(raw_chars: Any) -> List[SpecCharacterModel]:
    """Normalize a list of SpecCharacterModel objects or dicts into SpecCharacterModel instances."""
    parsed: List[SpecCharacterModel] = []
    if not isinstance(raw_chars, list):
        return parsed
    for item in raw_chars:
        if isinstance(item, SpecCharacterModel):
            parsed.append(item)
        elif isinstance(item, dict):
            parsed.append(SpecCharacterModel.from_dict(item))
    return parsed


def _resolve_local_image_path(raw_path: str, run_dir: Optional[Path]) -> Optional[Path]:
    """Resolve an absolute or run-dir-relative image path if it exists on disk."""
    raw = str(raw_path or "").strip()
    if not raw:
        return None
    candidate = Path(raw)
    if candidate.is_file():
        return candidate.resolve()
    if run_dir is not None:
        rel = run_dir / candidate
        if rel.is_file():
            return rel.resolve()
    return None


def _guess_mime_type(path: Path, explicit_mime: Optional[str] = None) -> str:
    """Resolve image MIME type preferring explicit valid image/* MIME type."""
    if explicit_mime and str(explicit_mime).strip().startswith("image/"):
        return str(explicit_mime).strip()
    guessed, _ = mimetypes.guess_type(str(path))
    return guessed if guessed and guessed.startswith("image/") else "image/png"


def build_multi_character_interaction_input(
    visual_prompt: str,
    scene_characters: Any,
    available_characters: Sequence[SpecCharacterModel],
    run_dir: Optional[Path] = None,
    fallback_text: str = "",
) -> Tuple[Any, List[str]]:
    """Build Gemini Omni Interactions API 'input' payload for multi-character scenes.

    Enforces Gemini Omni 1.2 Flash limits deterministically:
      - Max 2 characters per request
      - Max 3 reference images per character (chosen image_label first, then up to 2 others)
      - Max 6 reference images total per request

    Images are placed BEFORE the text prompt using inline base64 image objects.
    Characters and poses are described in natural language (NO deprecated <IMAGE_REF_0> tags).
    Returns (interaction_input, notes).
    """
    notes: List[str] = []
    prompt_base = f"Scene: {visual_prompt}".strip() if visual_prompt else fallback_text.strip()

    if not isinstance(scene_characters, list) or not scene_characters:
        return prompt_base, notes

    by_id: Dict[str, SpecCharacterModel] = {c.id: c for c in available_characters if c.id}
    matched_entries: List[Tuple[SpecCharacterModel, str]] = []
    seen_ids: set = set()
    for entry in scene_characters:
        if not isinstance(entry, dict):
            continue
        cid = str(entry.get("id") or "").strip()
        if not cid or cid in seen_ids or cid not in by_id:
            continue
        seen_ids.add(cid)
        chosen_label = str(entry.get("image_label") or "").strip()
        matched_entries.append((by_id[cid], chosen_label))

    if not matched_entries:
        return prompt_base, notes

    if len(matched_entries) > GOOGLE_VIDEO_MAX_CHARACTERS_PER_REQUEST:
        dropped_ids = [c.id for c, _ in matched_entries[GOOGLE_VIDEO_MAX_CHARACTERS_PER_REQUEST:]]
        note = (
            f"Capped characters from {len(matched_entries)} to {GOOGLE_VIDEO_MAX_CHARACTERS_PER_REQUEST} "
            f"for Gemini Omni request (dropped: {', '.join(dropped_ids)})."
        )
        notes.append(note)
        logger.warning(note)
        matched_entries = matched_entries[:GOOGLE_VIDEO_MAX_CHARACTERS_PER_REQUEST]

    image_parts: List[Dict[str, Any]] = []
    char_lines: List[str] = []
    total_images_sent = 0
    img_idx = 1

    for char_obj, chosen_label in matched_entries:
        # Order images: chosen image_label first, then remaining images in sort_order
        ordered_imgs: List[Tuple[Any, bool]] = []
        chosen_img = char_obj.get_image(chosen_label) if char_obj.images else None
        if chosen_img is not None:
            ordered_imgs.append((chosen_img, True))
        for img in char_obj.images:
            if chosen_img is not None and img is chosen_img:
                continue
            ordered_imgs.append((img, False))

        # Check per-character image cap
        if len(ordered_imgs) > GOOGLE_VIDEO_MAX_IMAGES_PER_CHARACTER:
            note = (
                f"Capped reference images for character '{char_obj.id}' from "
                f"{len(ordered_imgs)} to {GOOGLE_VIDEO_MAX_IMAGES_PER_CHARACTER} "
                f"(prioritized '{chosen_img.label if chosen_img else ''}')."
            )
            notes.append(note)
            logger.warning(note)
            ordered_imgs = ordered_imgs[:GOOGLE_VIDEO_MAX_IMAGES_PER_CHARACTER]

        remaining_budget = GOOGLE_VIDEO_MAX_TOTAL_IMAGES - total_images_sent
        if len(ordered_imgs) > remaining_budget:
            note = (
                f"Capped reference images for character '{char_obj.id}' to {remaining_budget} "
                f"to respect {GOOGLE_VIDEO_MAX_TOTAL_IMAGES}-image Gemini Omni request limit."
            )
            notes.append(note)
            logger.warning(note)
            ordered_imgs = ordered_imgs[:remaining_budget]

        img_descs: List[str] = []
        for img_obj, is_chosen in ordered_imgs:
            resolved_path = _resolve_local_image_path(img_obj.path, run_dir)
            if resolved_path is None:
                notes.append(
                    f"Skipped missing reference image '{img_obj.label}' ({img_obj.path}) for character '{char_obj.id}'."
                )
                continue
            mime_type = _guess_mime_type(resolved_path, img_obj.mime_type)
            image_b64 = base64.b64encode(resolved_path.read_bytes()).decode("ascii")
            image_parts.append({"type": "image", "mime_type": mime_type, "data": image_b64})
            role_desc = "selected pose" if is_chosen else "additional reference"
            label_desc = img_obj.label or "reference"
            img_descs.append(f"reference image {img_idx} ({label_desc} - {role_desc})")
            img_idx += 1
            total_images_sent += 1

        char_name = char_obj.name or char_obj.id
        desc_text = f"- {char_name}"
        if char_obj.description:
            desc_text += f" ({char_obj.description})"
        if img_descs:
            desc_text += f": {', '.join(img_descs)}."
        elif chosen_label:
            desc_text += f" (pose: {chosen_label})."
        char_lines.append(desc_text)

    prompt_sections: List[str] = []
    if char_lines:
        prompt_sections.append("Characters in this scene:\n" + "\n".join(char_lines))
    if prompt_base:
        prompt_sections.append(prompt_base)
    full_prompt = "\n\n".join(prompt_sections)

    if not image_parts:
        return full_prompt, notes

    return image_parts + [{"type": "text", "text": full_prompt}], notes


def check_google_video_cost_cap(
    durations_s: Sequence[int],
    max_clips: int = DEFAULT_GOOGLE_VIDEO_MAX_CLIPS,
    cost_cap_usd: float = DEFAULT_GOOGLE_VIDEO_COST_CAP_USD,
    cost_per_second_usd: float = DEFAULT_GOOGLE_VIDEO_COST_PER_SECOND_USD,
    already_spent_usd: float = 0.0,
    already_used_clips: int = 0,
    total_plan_scenes: Optional[int] = None,
) -> float:
    """Validate planned scene count and estimated total cost against configured caps.

    ``max_clips`` limits the number of scenes in the plan (not cumulative retry/timeout
    attempts). Repeat attempts are bounded by ``cost_cap_usd`` and per-scene attempt limits.
    Returns total estimated cost in USD (rounded to 4 decimals); raises ValueError otherwise.
    """
    _ = already_used_clips  # kept for backward compatibility; repeat attempts are bounded by cost cap & per-scene cap
    clip_count = len(durations_s)
    plan_scene_count = clip_count if total_plan_scenes is None else int(total_plan_scenes)
    total_seconds = sum(clamp_scene_duration_s(d) for d in durations_s)
    remaining_cost = total_seconds * float(cost_per_second_usd)
    prior_spent = float(already_spent_usd)
    total_estimated = prior_spent + remaining_cost
    rounded_remaining = round(remaining_cost, 4)
    rounded_total = round(total_estimated, 4)

    if plan_scene_count > int(max_clips):
        raise ValueError(
            f"Google Video cost guard refused generation: plan has {plan_scene_count} scenes, "
            f"which exceeds google_video_max_clips limit of {int(max_clips)} "
            f"(remaining {total_seconds}s, estimated cost ${rounded_total:.2f}, "
            f"cap ${float(cost_cap_usd):.2f})."
        )

    if total_estimated > float(cost_cap_usd) + _COST_EPSILON:
        if prior_spent > 0:
            raise ValueError(
                f"Google Video cost guard refused generation: already spent "
                f"${round(prior_spent, 4):.2f} + remaining {total_seconds}s x "
                f"${float(cost_per_second_usd):.2f}/s (${rounded_remaining:.2f}) = "
                f"${rounded_total:.2f} exceeds google_video_cost_cap_usd of "
                f"${float(cost_cap_usd):.2f} (google_video_max_clips limit {int(max_clips)})."
            )
        raise ValueError(
            f"Google Video cost guard refused generation: {total_seconds}s x "
            f"${float(cost_per_second_usd):.2f}/s = ${rounded_total:.2f} exceeds "
            f"google_video_cost_cap_usd of ${float(cost_cap_usd):.2f} "
            f"(google_video_max_clips limit {int(max_clips)})."
        )

    return rounded_total


class GoogleVideoProvider(VideoProvider):
    """Generates 9:16 video clips via the Gemini Omni Interactions REST API."""

    def __init__(
        self,
        google_video_model: Optional[str] = None,
        resolution: Optional[str] = None,
        cost_per_second_usd: Optional[float] = None,
        max_clips: Optional[int] = None,
        cost_cap_usd: Optional[float] = None,
        poll_interval_s: float = GOOGLE_VIDEO_POLL_INTERVAL_S,
        poll_timeout_s: float = GOOGLE_VIDEO_POLL_TIMEOUT_S,
        request_timeout_s: float = GOOGLE_VIDEO_REQUEST_TIMEOUT_S,
        retry_backoff_s: float = 1.0,
        user_id: str = "local",
    ):
        super().__init__(
            name="google_video",
            capabilities=Capabilities(
                supports_9x16=True,
                supports_reference_image=True,
                native_clip_s=float(GOOGLE_VIDEO_DEFAULT_DURATION_S),
                max_clip_s=float(GOOGLE_VIDEO_MAX_DURATION_S),
            ),
        )
        self.user_id: str = (user_id or "").strip() or "local"
        self._explicit_model = google_video_model is not None
        self._explicit_resolution = resolution is not None
        self._explicit_cost_per_second = cost_per_second_usd is not None
        self._explicit_max_clips = max_clips is not None
        self._explicit_cost_cap = cost_cap_usd is not None

        if google_video_model is None:
            self.google_video_model: Optional[str] = DEFAULT_GOOGLE_VIDEO_MODEL
        else:
            cleaned = _strip_model_prefix(google_video_model) if isinstance(google_video_model, str) else ""
            self.google_video_model = cleaned or None

        self.resolution: str = self._normalize_resolution(
            DEFAULT_GOOGLE_VIDEO_RESOLUTION if resolution is None else resolution
        )
        self.cost_per_second_usd: float = float(
            DEFAULT_GOOGLE_VIDEO_COST_PER_SECOND_USD
            if cost_per_second_usd is None
            else cost_per_second_usd
        )
        self.max_clips: int = int(DEFAULT_GOOGLE_VIDEO_MAX_CLIPS if max_clips is None else max_clips)
        self.cost_cap_usd: float = float(
            DEFAULT_GOOGLE_VIDEO_COST_CAP_USD if cost_cap_usd is None else cost_cap_usd
        )
        self.poll_interval_s: float = float(poll_interval_s)
        self.poll_timeout_s: float = float(poll_timeout_s)
        self.request_timeout_s: float = float(request_timeout_s)
        self.retry_backoff_s: float = float(retry_backoff_s)

        self.resolved_model: Optional[str] = None
        self.api_key: Optional[str] = None
        self.clips_generated: int = 0
        self.accepted_requests: int = 0
        self.accepted_or_attempted_requests: int = 0
        self.spent_usd: float = 0.0
        self.estimated_cost_usd: float = 0.0
        self.planned_estimated_cost_usd: float = 0.0
        self.spend_path: Optional[Path] = None
        self.spend_records: List[Dict[str, Any]] = []
        self.available_characters: List[SpecCharacterModel] = []
        self._run_dir: Optional[Path] = None
        self.last_scene_notes: Dict[Any, List[str]] = {}
        self._timings_lock = threading.Lock()

    @staticmethod
    def _normalize_resolution(raw: Any) -> str:
        res = str(raw or "").strip().lower()
        if res not in VALID_GOOGLE_VIDEO_RESOLUTIONS:
            raise ValueError(
                f"Invalid google_video_resolution '{raw}'. "
                f"Must be one of {sorted(VALID_GOOGLE_VIDEO_RESOLUTIONS)}."
            )
        return res

    def apply_settings(self, settings: Dict[str, Any], override_explicit: bool = False) -> None:
        """Apply Google Video configuration dictionary (from AI Settings or run overrides)."""
        if not isinstance(settings, dict):
            return

        if (override_explicit or not self._explicit_model) and "google_video_model" in settings:
            raw_model = settings.get("google_video_model")
            if isinstance(raw_model, str) and raw_model.strip():
                self.google_video_model = _strip_model_prefix(raw_model)
            else:
                self.google_video_model = None

        if (
            (override_explicit or not self._explicit_resolution)
            and settings.get("google_video_resolution") is not None
        ):
            self.resolution = self._normalize_resolution(settings["google_video_resolution"])

        if (
            (override_explicit or not self._explicit_cost_per_second)
            and settings.get("google_video_cost_per_second_usd") is not None
        ):
            self.cost_per_second_usd = float(settings["google_video_cost_per_second_usd"])

        if (
            (override_explicit or not self._explicit_max_clips)
            and settings.get("google_video_max_clips") is not None
        ):
            self.max_clips = int(settings["google_video_max_clips"])

        if (
            (override_explicit or not self._explicit_cost_cap)
            and settings.get("google_video_cost_cap_usd") is not None
        ):
            self.cost_cap_usd = float(settings["google_video_cost_cap_usd"])

    def load_spend(self, spend_path: Union[str, Path]) -> float:
        """Load persistent spend ledger from video_gen/spend.json (if present) and resume counters."""
        path = Path(spend_path)
        self.spend_path = path
        if not path.is_file():
            return self.spent_usd
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return self.spent_usd
        if not isinstance(data, dict):
            return self.spent_usd

        raw_requests = data.get("requests")
        self.spend_records = [r for r in raw_requests if isinstance(r, dict)] if isinstance(raw_requests, list) else []

        raw_spent = data.get("spent_usd")
        if raw_spent is not None and not isinstance(raw_spent, bool):
            try:
                parsed = float(raw_spent)
                loaded_spent = parsed if math.isfinite(parsed) and parsed >= 0 else 0.0
            except (TypeError, ValueError):
                loaded_spent = 0.0
        else:
            loaded_spent = sum(
                float(r.get("cost_usd", 0.0) or 0.0)
                for r in self.spend_records
            )

        self.spent_usd = round(loaded_spent, 4)
        self.estimated_cost_usd = self.spent_usd
        self.accepted_or_attempted_requests = len(self.spend_records)
        self.accepted_requests = sum(
            1 for r in self.spend_records if r.get("status") in ("accepted", "failed_after_accept")
        )
        return self.spent_usd

    def save_spend(self) -> Optional[Path]:
        """Atomically persist spend ledger to video_gen/spend.json."""
        if self.spend_path is None:
            return None
        self.spend_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "engine": self.name,
            "spent_usd": round(self.spent_usd, 4),
            "requests": self.spend_records,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        tmp_path = self.spend_path.with_suffix(".json.tmp")
        tmp_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        os.replace(tmp_path, self.spend_path)
        return self.spend_path

    def _record_request(
        self,
        scene_id: Any,
        duration_s: int,
        cost_usd: float,
        status: str,
        error: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Record a billed/potentially-billed request and persist spend.json immediately."""
        entry: Dict[str, Any] = {
            "scene_id": scene_id,
            "duration_s": duration_s,
            "cost_usd": round(cost_usd, 4),
            "status": status,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        if error:
            entry["error"] = _redact_key(error, self.api_key)

        self.spend_records.append(entry)
        self.accepted_or_attempted_requests += 1
        if status in ("accepted", "failed_after_accept"):
            self.accepted_requests += 1
        self.spent_usd = round(self.spent_usd + cost_usd, 4)
        self.estimated_cost_usd = self.spent_usd
        self.save_spend()
        return entry

    def attempts_for_scene(self, scene_id: Any) -> int:
        """Return number of recorded attempts for scene_id in the spend ledger."""
        target = str(scene_id)
        return sum(1 for r in self.spend_records if str(r.get("scene_id")) == target)

    def check_cost_guard(
        self,
        planned_durations_s: Sequence[int],
        *,
        total_plan_scenes: Optional[int] = None,
        planned_scene_ids: Optional[Sequence[Any]] = None,
    ) -> float:
        """Refuse generation before any HTTP request if plan scenes, per-scene attempts, or cost exceed caps."""
        if planned_scene_ids is not None:
            for sid in planned_scene_ids:
                prior = self.attempts_for_scene(sid)
                if prior >= GOOGLE_VIDEO_MAX_ATTEMPTS_PER_SCENE:
                    raise ValueError(
                        f"Google Video cost guard refused generation: scene '{sid}' already has "
                        f"{prior} recorded attempts (max {GOOGLE_VIDEO_MAX_ATTEMPTS_PER_SCENE} attempts per scene)."
                    )

        estimated = check_google_video_cost_cap(
            durations_s=planned_durations_s,
            max_clips=self.max_clips,
            cost_cap_usd=self.cost_cap_usd,
            cost_per_second_usd=self.cost_per_second_usd,
            already_spent_usd=self.spent_usd,
            already_used_clips=self.accepted_or_attempted_requests,
            total_plan_scenes=total_plan_scenes,
        )
        self.planned_estimated_cost_usd = estimated
        return estimated

    def get_cost_metadata(self) -> Dict[str, Any]:
        """Return cost and engine metadata for clips.json reporting."""
        return {
            "engine": self.name,
            "google_video_model": self.resolved_model or self.google_video_model,
            "google_video_resolution": self.resolution,
            "estimated_cost_usd": round(self.estimated_cost_usd, 4),
            "spent_usd": round(self.spent_usd, 4),
            "cost_per_second_usd": self.cost_per_second_usd,
            "accepted_requests": self.accepted_requests,
            "accepted_or_attempted_requests": self.accepted_or_attempted_requests,
            "max_clips": self.max_clips,
            "max_attempts_per_scene": GOOGLE_VIDEO_MAX_ATTEMPTS_PER_SCENE,
            "cost_cap_usd": self.cost_cap_usd,
        }

    def _resolve_model(self) -> str:
        """Probe available Gemini Omni models and validate the configured model."""
        assert self.api_key is not None
        available = list_google_video_models(
            api_key=self.api_key,
            timeout_s=int(min(self.request_timeout_s, 30)),
            user_id=self.user_id,
        )
        if not available:
            raise RuntimeError(
                "No Gemini Omni video models are available for the configured GEMINI_API_KEY."
            )

        if self.google_video_model:
            configured = _strip_model_prefix(self.google_video_model)
            if configured not in available:
                avail_str = ", ".join(available)
                raise ValueError(
                    f"Configured google_video_model '{configured}' is not available. "
                    f"Available Gemini Omni models: [{avail_str}]"
                )
            self.resolved_model = configured
            return configured

        avail_str = ", ".join(available)
        raise ValueError(
            f"google_video_model is empty. Set a valid Gemini Omni model. "
            f"Available Gemini Omni models: [{avail_str}]"
        )

    def prepare(self, run_ctx: Dict[str, Any], character: CharacterModel) -> None:
        """Load settings & persistent spend, enforce planned cost cap, resolve API key, and validate model."""
        _ = character
        if isinstance(run_ctx, dict):
            if run_ctx.get("run_dir"):
                self._run_dir = Path(run_ctx["run_dir"])
            self.available_characters = _parse_spec_characters(run_ctx.get("characters"))

            raw_uid = run_ctx.get("user_id")
            if raw_uid is not None and str(raw_uid).strip():
                new_uid = str(raw_uid).strip()
                if new_uid != self.user_id:
                    self.api_key = None
                    self.resolved_model = None
                self.user_id = new_uid

            spend_target: Optional[Path] = None
            if run_ctx.get("agent_dir"):
                spend_target = Path(run_ctx["agent_dir"]) / "spend.json"
            elif run_ctx.get("run_dir"):
                spend_target = Path(run_ctx["run_dir"]) / "video_gen" / "spend.json"
            if spend_target is not None and self.spend_path != spend_target:
                self.load_spend(spend_target)

        if isinstance(run_ctx, dict) and isinstance(run_ctx.get("video_settings"), dict):
            self.apply_settings(run_ctx["video_settings"])
        else:
            stored_settings = _load_video_settings(user_id=self.user_id)
            if stored_settings:
                self.apply_settings(stored_settings)

        # Fail before any HTTP calls if planned scenes violate cost guard
        if isinstance(run_ctx, dict):
            total_plan_scenes = run_ctx.get("total_plan_scenes")
            planned_scene_ids = run_ctx.get("planned_scene_ids")
            if run_ctx.get("planned_durations") is not None:
                self.check_cost_guard(
                    list(run_ctx["planned_durations"]),
                    total_plan_scenes=total_plan_scenes,
                    planned_scene_ids=planned_scene_ids,
                )
            elif run_ctx.get("planned_clips") is not None:
                planned_count = int(run_ctx["planned_clips"])
                self.check_cost_guard(
                    [GOOGLE_VIDEO_DEFAULT_DURATION_S] * planned_count,
                    total_plan_scenes=total_plan_scenes,
                    planned_scene_ids=planned_scene_ids,
                )

        self.api_key = _resolve_gemini_api_key(user_id=self.user_id)
        self._resolve_model()

    def _check_running_cap(self, duration_s: int, scene_id: Any = None) -> float:
        """Refuse a scene request if per-scene attempts or cumulative cost would exceed caps."""
        if scene_id is not None:
            prior_attempts = self.attempts_for_scene(scene_id)
            if prior_attempts >= GOOGLE_VIDEO_MAX_ATTEMPTS_PER_SCENE:
                raise ValueError(
                    f"Google Video running cost guard refused request: scene '{scene_id}' already has "
                    f"{prior_attempts} recorded attempts (max {GOOGLE_VIDEO_MAX_ATTEMPTS_PER_SCENE} attempts per scene)."
                )
        scene_cost = duration_s * self.cost_per_second_usd
        next_total = self.spent_usd + scene_cost
        if next_total > self.cost_cap_usd + _COST_EPSILON:
            raise ValueError(
                f"Google Video running cost guard refused request: cumulative cost "
                f"${round(self.spent_usd, 4):.2f} + ${round(scene_cost, 4):.2f} = "
                f"${round(next_total, 4):.2f} exceeds google_video_cost_cap_usd of "
                f"${self.cost_cap_usd:.2f}."
            )
        return scene_cost

    def generate(
        self,
        scene: Dict[str, Any],
        character: CharacterModel,
        out_path: Path,
        target: Optional[Dict[str, Any]] = None,
    ) -> ClipInfo:
        """Generate a clip via Gemini Omni Interactions API, fetch/decode video, and probe."""
        target = target or {}
        scene_id = scene.get("id", 1)

        raw_uid = target.get("user_id")
        if raw_uid is not None and str(raw_uid).strip():
            eff_uid = str(raw_uid).strip()
            if eff_uid != self.user_id:
                self.user_id = eff_uid
                self.api_key = None
                self.resolved_model = None

        if not self.api_key:
            self.api_key = _resolve_gemini_api_key(user_id=self.user_id)
        if not self.resolved_model:
            self._resolve_model()

        raw_dur = target.get("duration_s", scene.get("duration_hint_s"))
        duration_s = clamp_scene_duration_s(raw_dur)

        # Refuse BEFORE sending HTTP POST if accepting this request would exceed caps
        scene_cost = self._check_running_cap(duration_s, scene_id=scene_id)

        available_chars = (
            _parse_spec_characters(target.get("available_characters"))
            if target.get("available_characters") is not None
            else self.available_characters
        )
        visual_prompt = str(scene.get("visual_prompt", "")).strip()
        fallback_text = str(scene.get("narration", "")).strip()

        if available_chars:
            interaction_input, scene_notes = build_multi_character_interaction_input(
                visual_prompt=visual_prompt,
                scene_characters=scene.get("characters"),
                available_characters=available_chars,
                run_dir=self._run_dir,
                fallback_text=fallback_text,
            )
            with self._timings_lock:
                self.last_scene_notes[scene_id] = list(scene_notes)
        else:
            prompt_parts: List[str] = []
            if character and character.locked_block:
                prompt_parts.append(character.locked_block)
            if visual_prompt:
                prompt_parts.append(f"Scene: {visual_prompt}")
            prompt = "\n\n".join(prompt_parts) or fallback_text
            interaction_input = _build_interaction_input(prompt=prompt, character=character)
            with self._timings_lock:
                self.last_scene_notes[scene_id] = []

        # POST /v1beta/interactions (retries at most once on 429/5xx; NEVER on Timeout/ConnectionError)
        payload = self._post_interaction(
            prompt=interaction_input,
            duration_s=duration_s,
            scene_id=scene_id,
            scene_cost=scene_cost,
        )

        # Request was accepted (HTTP 2xx): count & persist it immediately,
        # even if response parsing, file polling, downloading, or probing fails later.
        entry = self._record_request(
            scene_id=scene_id,
            duration_s=duration_s,
            cost_usd=scene_cost,
            status="accepted",
        )

        try:
            video_item = _parse_interaction_video(payload)
            out_path = Path(out_path)
            out_path.parent.mkdir(parents=True, exist_ok=True)

            if "data" in video_item:
                raw_data = video_item["data"].strip()
                if "," in raw_data and raw_data.startswith("data:"):
                    raw_data = raw_data.split(",", 1)[1]
                try:
                    video_bytes = base64.b64decode(raw_data)
                except Exception as exc:
                    raise RuntimeError(f"Failed to decode base64 video data: {exc}") from exc
                out_path.write_bytes(video_bytes)
            else:
                video_uri = video_item["uri"]
                file_id = _extract_file_id(video_uri)
                self._wait_for_file_active(file_id)
                self._download_clip(video_uri=video_uri, dest_path=out_path)

            # Always probe actual video file on disk; never trust API metadata
            probed_dur, probed_w, probed_h = probe_video(out_path)
        except Exception as exc:
            entry["status"] = "failed_after_accept"
            entry["error"] = _redact_key(str(exc), self.api_key)
            self.save_spend()
            raise

        self.clips_generated += 1

        return ClipInfo(
            scene_id=scene_id,
            path=str(out_path),
            duration_s=probed_dur,
            width=probed_w,
            height=probed_h,
            provider=self.name,
        )

    def _post_interaction(
        self,
        prompt: Any,
        duration_s: int,
        *,
        scene_id: Any = None,
        scene_cost: Optional[float] = None,
    ) -> Dict[str, Any]:
        """POST /v1beta/interactions with at most one retry ONLY on HTTP 429 or 5xx.

        NEVER retries after requests.Timeout or requests.ConnectionError because the
        request may already have been accepted and billed; counts both toward spend.
        """
        assert self.api_key is not None and self.resolved_model is not None
        url = f"{GEMINI_API_BASE}/interactions"
        headers = {
            "x-goog-api-key": self.api_key,
            "Content-Type": "application/json",
        }
        body = {
            "model": self.resolved_model,
            "input": prompt,
            "response_format": {
                "type": "video",
                "aspect_ratio": "9:16",
                "resolution": self.resolution,
                "duration": f"{duration_s}s",
                "delivery": "uri",
            },
            "background": False,
            "store": False,
            "stream": False,
        }

        max_attempts = 2  # initial attempt + at most 1 retry on 429/5xx
        for attempt in range(max_attempts):
            try:
                resp = requests.post(
                    url,
                    headers=headers,
                    json=body,
                    timeout=self.request_timeout_s,
                )
            except requests.Timeout as exc:
                # NEVER retry timeouts: clip may already be billed.
                if scene_cost is not None:
                    self._record_request(
                        scene_id=scene_id,
                        duration_s=duration_s,
                        cost_usd=scene_cost,
                        status="timeout",
                        error=str(exc),
                    )
                raise TimeoutError(
                    f"Google Video request timed out (not retried to avoid double billing): "
                    f"{_redact_key(str(exc), self.api_key)}"
                ) from exc
            except requests.ConnectionError as exc:
                # NEVER retry dropped connections: request may already be billed.
                if scene_cost is not None:
                    self._record_request(
                        scene_id=scene_id,
                        duration_s=duration_s,
                        cost_usd=scene_cost,
                        status="connection_error",
                        error=str(exc),
                    )
                raise RuntimeError(
                    f"Google Video connection error (not retried to avoid double billing): "
                    f"{_redact_key(str(exc), self.api_key)}"
                ) from exc
            except Exception as exc:
                raise RuntimeError(
                    f"Google Video request failed: {_redact_key(str(exc), self.api_key)}"
                ) from exc

            if resp.status_code == 429 or 500 <= resp.status_code < 600:
                if attempt + 1 < max_attempts:
                    if self.retry_backoff_s > 0:
                        time.sleep(self.retry_backoff_s)
                    continue
                raise RuntimeError(
                    f"Google Video generation failed after retry (HTTP {resp.status_code}): "
                    f"{_redact_key(resp.text, self.api_key)}"
                )

            if resp.status_code >= 400:
                raise RuntimeError(
                    f"Google Video generation failed (HTTP {resp.status_code}): "
                    f"{_redact_key(resp.text, self.api_key)}"
                )

            data = resp.json() or {}
            if not isinstance(data, dict):
                raise RuntimeError("Google Video API returned an invalid JSON payload.")
            return data

        raise RuntimeError("Google Video generation failed unexpectedly.")

    def _wait_for_file_active(self, file_id: str) -> Dict[str, Any]:
        """Poll GET /v1beta/files/{file_id} until state is ACTIVE, FAILED, or timeout."""
        assert self.api_key is not None
        url = f"{GEMINI_API_BASE}/files/{file_id}"
        headers = {"x-goog-api-key": self.api_key}
        deadline = time.monotonic() + self.poll_timeout_s

        while True:
            try:
                resp = requests.get(
                    url,
                    headers=headers,
                    timeout=min(self.request_timeout_s, 30.0),
                )
            except Exception as exc:
                raise RuntimeError(
                    f"Google Video file status poll failed for {file_id}: "
                    f"{_redact_key(str(exc), self.api_key)}"
                ) from exc

            if resp.status_code >= 400:
                raise RuntimeError(
                    f"Google Video file status poll failed (HTTP {resp.status_code}): "
                    f"{_redact_key(resp.text, self.api_key)}"
                )

            data = resp.json() or {}
            state = _parse_file_state(data)
            if state == "ACTIVE":
                return data
            if state == "FAILED":
                err_detail = _redact_key(str(data.get("error", "")), self.api_key)
                suffix = f": {err_detail}" if err_detail else ""
                raise RuntimeError(f"Gemini file processing FAILED for {file_id}{suffix}")

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(
                    f"Gemini file {file_id} did not become ACTIVE within {self.poll_timeout_s}s "
                    f"(last state: {state or 'UNKNOWN'})."
                )
            time.sleep(min(self.poll_interval_s, remaining))

    def _download_clip(self, video_uri: str, dest_path: Path) -> None:
        """Download clip bytes, sending x-goog-api-key ONLY to generativelanguage.googleapis.com."""
        assert self.api_key is not None
        download_url = _normalize_download_url(video_uri)
        host = (urlparse(download_url).hostname or "").lower()
        headers = {"x-goog-api-key": self.api_key} if host == GEMINI_API_HOST else None

        try:
            resp = requests.get(
                download_url,
                headers=headers,
                timeout=self.request_timeout_s,
            )
        except Exception as exc:
            raise RuntimeError(
                f"Failed to download Google Video clip: {_redact_key(str(exc), self.api_key)}"
            ) from exc

        if resp.status_code >= 400:
            raise RuntimeError(
                f"Failed to download Google Video clip (HTTP {resp.status_code}): "
                f"{_redact_key(resp.text, self.api_key)}"
            )

        dest_path.parent.mkdir(parents=True, exist_ok=True)
        dest_path.write_bytes(resp.content)


# Register engine
register_provider("google_video", GoogleVideoProvider)
