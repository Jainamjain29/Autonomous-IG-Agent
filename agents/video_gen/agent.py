"""Video Gen Agent: generates video clips for each planned scene using swappable engines."""
from __future__ import annotations

import concurrent.futures
import os
import re
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

import yaml

from core.agent import BaseAgent
from core.contracts import (
    AgentResult,
    AgentTask,
    CharacterImage as SpecCharacterImage,
    CharacterModel as SpecCharacterModel,
)
from core.llm.providers import LLMQuotaExhaustedError, format_reset_ist, redact_secrets
from core.runfolder import append_event
from agents.video_gen.defaults import (
    DEFAULT_GOOGLE_VIDEO_COST_CAP_USD,
    DEFAULT_GOOGLE_VIDEO_COST_PER_SECOND_USD,
    DEFAULT_GOOGLE_VIDEO_MAX_CLIPS,
    DEFAULT_GOOGLE_VIDEO_MODEL,
    DEFAULT_GOOGLE_VIDEO_RESOLUTION,
    DEFAULT_PROVIDER,
    ENGINE_RETRIES,
    MAX_SCENE_RETRIES,
    clamp_scene_duration_s,
    estimate_ai_code_duration_s,
)
from agents.video_gen.probe import probe_video
from agents.video_gen.providers import CharacterModel, get_provider, resolve_provider_name


def _safe_append_event(run_dir: Union[str, Path], event_type: str, data: Optional[Dict[str, Any]] = None) -> None:
    try:
        append_event(run_dir, event_type, data)
    except Exception:
        pass


def _load_video_settings(user_id: str = "local") -> Dict[str, Any]:
    """Read per-user video settings from core.settings.service when available."""
    effective_user_id = (user_id or "").strip() or "local"
    try:
        from core.settings.service import get_video_settings

        settings = get_video_settings(user_id=effective_user_id)
        return settings if isinstance(settings, dict) else {}
    except Exception:
        return {}


class VideoGenAgent(BaseAgent):
    """Generates visual clips for each planned scene through a pluggable engine layer."""

    def __init__(self):
        super().__init__(name="video_gen")

    def run(self, task: AgentTask) -> AgentResult:
        """Execute video generation workflow for all planned scenes."""
        user_id = (
            getattr(task, "user_id", None)
            or getattr(task.spec, "user_id", None)
            or "local"
        )
        user_id = str(user_id).strip() or "local"

        try:
            agent_dir = self.get_agent_dir(task)
            clips_dir = agent_dir / "clips"
            clips_dir.mkdir(parents=True, exist_ok=True)
        except Exception as e:
            err_msg = f"Failed to initialize video_gen agent directory: {e}"
            return AgentResult(status="failed", error=err_msg, summary=err_msg)

        # 1. Load scenes from content/plan.json
        try:
            plan = self.read_input_json(task, "content", "plan.json")
        except Exception as e:
            err_msg = f"Failed to load content/plan.json: {e}"
            _safe_append_event(task.run_dir, "video_gen_error", {"error": err_msg})
            return AgentResult(status="failed", error=err_msg, summary=err_msg)

        scenes: List[Dict[str, Any]] = plan.get("scenes", [])
        if not scenes:
            err_msg = "No scenes found in content/plan.json"
            _safe_append_event(task.run_dir, "video_gen_error", {"error": err_msg})
            return AgentResult(status="failed", error=err_msg, summary=err_msg)

        # 2. Read spec.yaml and per-user video settings
        spec_yaml: Dict[str, Any] = {}
        spec_path = Path(task.run_dir) / "spec.yaml"
        if spec_path.is_file():
            try:
                with open(spec_path, "r", encoding="utf-8") as f:
                    spec_yaml = yaml.safe_load(f) or {}
            except Exception:
                pass

        video_settings = _load_video_settings(user_id=user_id)

        # Merge run-level video configuration dicts (extra.video > spec.video > spec_yaml.video)
        video_cfg: Dict[str, Any] = {}
        if isinstance(spec_yaml.get("video"), dict):
            video_cfg.update(spec_yaml["video"])
        if isinstance(getattr(task.spec, "video", None), dict):
            video_cfg.update(task.spec.video)
        if isinstance(task.spec.extra, dict) and isinstance(task.spec.extra.get("video"), dict):
            video_cfg.update(task.spec.extra["video"])

        # Engine resolution order:
        # 1. Run override: spec.video_engine (or fallback run-level video.provider)
        # 2. Per-user setting: core.settings.service.get_video_settings()["video_engine"]
        # 3. Default: defaults.DEFAULT_PROVIDER ("ai_code")
        spec_video_engine = getattr(task.spec, "video_engine", None)
        if isinstance(spec_video_engine, str) and spec_video_engine.strip():
            raw_provider_name = spec_video_engine.strip()
        elif video_cfg.get("provider"):
            raw_provider_name = str(video_cfg["provider"]).strip()
        elif video_settings.get("video_engine"):
            raw_provider_name = str(video_settings["video_engine"]).strip()
        else:
            raw_provider_name = DEFAULT_PROVIDER

        # Normalize legacy aliases to their canonical engine name
        provider_name = resolve_provider_name(raw_provider_name)

        # Resolve engine (unknown or removed names raise a clear ValueError listing available engines)
        try:
            engine = get_provider(provider_name)
        except Exception as e:
            err_msg = f"Failed to load video engine: {e}"
            _safe_append_event(task.run_dir, "video_gen_error", {"error": err_msg})
            return AgentResult(status="failed", error=err_msg, summary=err_msg)

        # Merge effective Google Video settings (run overrides > per-user settings > defaults)
        raw_model = video_cfg.get(
            "google_video_model",
            video_settings.get("google_video_model", DEFAULT_GOOGLE_VIDEO_MODEL),
        )
        effective_google_video_settings: Dict[str, Any] = {
            "google_video_model": DEFAULT_GOOGLE_VIDEO_MODEL if raw_model is None else raw_model,
            "google_video_resolution": video_cfg.get(
                "google_video_resolution",
                video_settings.get("google_video_resolution", DEFAULT_GOOGLE_VIDEO_RESOLUTION),
            ),
            "google_video_cost_per_second_usd": float(
                video_cfg.get(
                    "google_video_cost_per_second_usd",
                    video_settings.get(
                        "google_video_cost_per_second_usd",
                        DEFAULT_GOOGLE_VIDEO_COST_PER_SECOND_USD,
                    ),
                )
            ),
            "google_video_max_clips": int(
                video_cfg.get(
                    "google_video_max_clips",
                    video_settings.get("google_video_max_clips", DEFAULT_GOOGLE_VIDEO_MAX_CLIPS),
                )
            ),
            "google_video_cost_cap_usd": float(
                video_cfg.get(
                    "google_video_cost_cap_usd",
                    video_settings.get(
                        "google_video_cost_cap_usd",
                        DEFAULT_GOOGLE_VIDEO_COST_CAP_USD,
                    ),
                )
            ),
        }

        # Pre-scan scenes to identify resumable existing valid clips vs scenes needing generation
        scene_plan: List[Dict[str, Any]] = []
        for idx, scene in enumerate(scenes):
            scene_id = scene.get("id", idx + 1)
            safe_id = re.sub(r"[^a-zA-Z0-9_\-]", "_", str(scene_id))
            out_clip_path = clips_dir / f"scene_{safe_id}.mp4"
            legacy_clip_path = agent_dir / f"scene_{safe_id}.mp4"

            existing_valid_path: Optional[Path] = None
            existing_probe: Optional[tuple[float, int, int]] = None
            for candidate in (out_clip_path, legacy_clip_path):
                if candidate.is_file():
                    try:
                        dur, w, h = probe_video(candidate)
                        if dur > 0 and w > 0 and h > 0:
                            existing_valid_path = candidate
                            existing_probe = (dur, w, h)
                            break
                    except Exception:
                        pass

            scene_plan.append({
                "scene": scene,
                "scene_id": scene_id,
                "out_clip_path": out_clip_path,
                "existing_valid_path": existing_valid_path,
                "existing_probe": existing_probe,
            })

        planned_scene_ids = [
            item["scene_id"]
            for item in scene_plan
            if item["existing_valid_path"] is None
        ]
        planned_durations = [
            clamp_scene_duration_s(item["scene"].get("duration_hint_s"))
            for item in scene_plan
            if item["existing_valid_path"] is None
        ]
        scenes_to_generate = len(planned_durations)

        # Apply Google Video settings, load persistent spend, and enforce cost guard BEFORE prepare() / any HTTP call
        if engine.name == "google_video":
            if hasattr(engine, "apply_settings"):
                engine.apply_settings(effective_google_video_settings, override_explicit=True)
            if hasattr(engine, "load_spend"):
                engine.load_spend(agent_dir / "spend.json")
            try:
                if hasattr(engine, "check_cost_guard"):
                    engine.check_cost_guard(
                        planned_durations,
                        total_plan_scenes=len(scenes),
                        planned_scene_ids=planned_scene_ids,
                    )
            except Exception as e:
                err_msg = f"Google Video cost guard refused generation: {e}"
                _safe_append_event(task.run_dir, "video_gen_error", {"error": err_msg})
                return AgentResult(status="failed", error=err_msg, summary=err_msg)

        # Resolve multi-character definitions (task.spec.characters > spec_yaml.characters)
        raw_spec_chars = list(getattr(task.spec, "characters", None) or [])
        if not raw_spec_chars and isinstance(spec_yaml.get("characters"), list):
            raw_spec_chars = list(spec_yaml["characters"])

        spec_characters: List[SpecCharacterModel] = []
        for raw_c in raw_spec_chars:
            if isinstance(raw_c, SpecCharacterModel):
                c_obj = raw_c
            elif isinstance(raw_c, dict):
                c_obj = SpecCharacterModel.from_dict(raw_c)
            else:
                continue
            resolved_imgs: List[SpecCharacterImage] = []
            for img in c_obj.images:
                img_path_str = str(img.path or "").strip()
                if img_path_str:
                    raw_p = Path(img_path_str)
                    if raw_p.is_file():
                        img_path_str = str(raw_p.resolve())
                    else:
                        run_rel = Path(task.run_dir) / raw_p
                        if run_rel.is_file():
                            img_path_str = str(run_rel.resolve())
                resolved_imgs.append(
                    SpecCharacterImage(
                        label=img.label,
                        path=img_path_str,
                        mime_type=img.mime_type,
                        sort_order=img.sort_order,
                    )
                )
            spec_characters.append(
                SpecCharacterModel(
                    id=c_obj.id,
                    name=c_obj.name,
                    description=c_obj.description,
                    images=resolved_imgs,
                )
            )

        # Build legacy CharacterModel (kept empty when multi-character mode is active)
        if spec_characters:
            character = CharacterModel.build(description="", reference_image=None)
        else:
            char_desc = (
                task.spec.character_text
                or spec_yaml.get("character_text")
                or (spec_yaml.get("character", {}).get("description") if isinstance(spec_yaml.get("character"), dict) else "")
                or ""
            )
            char_img = (
                task.spec.character_image
                or spec_yaml.get("character_image")
                or (spec_yaml.get("character", {}).get("image") if isinstance(spec_yaml.get("character"), dict) else None)
            )
            if char_img:
                raw_char_path = Path(str(char_img).strip())
                if raw_char_path.is_file():
                    char_img = str(raw_char_path.resolve())
                else:
                    run_relative = Path(task.run_dir) / raw_char_path
                    if run_relative.is_file():
                        char_img = str(run_relative.resolve())
            character = CharacterModel.build(description=char_desc, reference_image=char_img)

        # 3. Prepare engine for run
        user_id = (
            getattr(task, "user_id", None)
            or getattr(task.spec, "user_id", None)
            or "local"
        )
        user_id = str(user_id).strip() or "local"

        def _quota_pause_result(info: Dict[str, Any]) -> AgentResult:
            reset_at_utc = info.get("quota_reset_at")
            reset_ist = info.get("quota_reset_ist") or "unknown"
            redacted_msg = info.get("error") or "LLM quota exhausted"
            return AgentResult(
                status="waiting_for_quota",
                summary=f"Paused: quota reached. Resets at {reset_ist}",
                error=redacted_msg,
                meta={
                    "quota_reset_at": reset_at_utc,
                    "quota_reset_ist": reset_ist,
                },
            )

        def _extract_quota_info(qe: LLMQuotaExhaustedError) -> Dict[str, Any]:
            reset_at_utc = getattr(qe, "reset_at_utc", None)
            reset_ist = getattr(qe, "reset_ist", None)
            if not reset_at_utc or not reset_ist:
                reset_at_utc, reset_ist = format_reset_ist(getattr(qe, "retry_after_s", None))
            return {
                "quota_reset_at": reset_at_utc,
                "quota_reset_ist": reset_ist,
                "error": redact_secrets(str(qe)),
            }

        run_ctx: Dict[str, Any] = {
            "run_id": task.run_id,
            "run_dir": task.run_dir,
            "agent_dir": agent_dir,
            "user_id": user_id,
            "characters": spec_characters,
            "planned_clips": scenes_to_generate,
            "planned_durations": planned_durations,
            "total_plan_scenes": len(scenes),
            "planned_scene_ids": planned_scene_ids,
            "video_settings": (
                effective_google_video_settings if engine.name == "google_video" else video_settings
            ),
        }
        try:
            engine.prepare(run_ctx=run_ctx, character=character)
            _safe_append_event(task.run_dir, "video_gen_prepared", {"provider": engine.name})
        except LLMQuotaExhaustedError as qe:
            q_info = _extract_quota_info(qe)
            _safe_append_event(task.run_dir, "video_gen_waiting_for_quota", q_info)
            return _quota_pause_result(q_info)
        except Exception as e:
            err_msg = f"Engine prepare failed ({engine.name}): {e}"
            _safe_append_event(task.run_dir, "video_gen_error", {"error": err_msg})
            return AgentResult(status="failed", error=err_msg, summary=err_msg)

        # 4. Generate clips for each scene (resumable; up to 2 parallel for ai_code on >=2 CPUs)
        retries = ENGINE_RETRIES.get(engine.name, MAX_SCENE_RETRIES)
        event_lock = threading.Lock()
        quota_event = threading.Event()
        quota_lock = threading.Lock()
        quota_info: Dict[str, Any] = {}
        records_by_idx: Dict[int, Dict[str, Any]] = {}
        pending_items: List[Tuple[int, Dict[str, Any]]] = []

        def _locked_event(event_type: str, data: Optional[Dict[str, Any]] = None) -> None:
            with event_lock:
                _safe_append_event(task.run_dir, event_type, data)

        def _read_scene_timings(scene_id: Any) -> Dict[str, float]:
            timings_map = getattr(engine, "last_scene_timings", None)
            if not isinstance(timings_map, dict):
                return {}
            lock = getattr(engine, "_timings_lock", None)
            if lock is not None and hasattr(lock, "__enter__") and hasattr(lock, "__exit__"):
                with lock:
                    raw = timings_map.get(scene_id)
                    return dict(raw) if isinstance(raw, dict) else {}
            raw = timings_map.get(scene_id)
            return dict(raw) if isinstance(raw, dict) else {}

        def _read_scene_model(scene_id: Any) -> Optional[str]:
            models_map = getattr(engine, "last_scene_models", None)
            if not isinstance(models_map, dict):
                return None
            lock = getattr(engine, "_timings_lock", None)
            if lock is not None and hasattr(lock, "__enter__") and hasattr(lock, "__exit__"):
                with lock:
                    raw = models_map.get(scene_id)
            else:
                raw = models_map.get(scene_id)
            return raw.strip() if isinstance(raw, str) and raw.strip() else None

        def _read_scene_layout(scene_id: Any) -> Optional[Dict[str, Any]]:
            layout_map = getattr(engine, "last_scene_layout", None)
            if not isinstance(layout_map, dict):
                return None
            lock = getattr(engine, "_timings_lock", None)
            if lock is not None and hasattr(lock, "__enter__") and hasattr(lock, "__exit__"):
                with lock:
                    raw = layout_map.get(scene_id)
                    return dict(raw) if isinstance(raw, dict) else None
            raw = layout_map.get(scene_id)
            return dict(raw) if isinstance(raw, dict) else None

        def _read_scene_notes(scene_id: Any) -> List[str]:
            notes_map = getattr(engine, "last_scene_notes", None)
            if not isinstance(notes_map, dict):
                return []
            lock = getattr(engine, "_timings_lock", None)
            if lock is not None and hasattr(lock, "__enter__") and hasattr(lock, "__exit__"):
                with lock:
                    raw = notes_map.get(scene_id)
                    return [str(n) for n in raw] if isinstance(raw, list) else []
            raw = notes_map.get(scene_id)
            return [str(n) for n in raw] if isinstance(raw, list) else []

        for idx, item in enumerate(scene_plan):
            scene_id = item["scene_id"]
            existing_valid_path = item["existing_valid_path"]
            existing_probe = item["existing_probe"]

            if existing_valid_path and existing_probe:
                rel_path = str(existing_valid_path.relative_to(task.run_dir)).replace("\\", "/")
                dur, w, h = existing_probe
                records_by_idx[idx] = {
                    "scene_id": scene_id,
                    "path": rel_path,
                    "duration_s": dur,
                    "width": w,
                    "height": h,
                    "provider": engine.name,
                }
                _locked_event("video_gen_clip_skipped", {
                    "scene_id": scene_id,
                    "reason": "existing_valid_clip",
                    "path": rel_path,
                })
            else:
                pending_items.append((idx, item))

        def _record_quota_hit(qe: LLMQuotaExhaustedError, scene_id: Any) -> None:
            q_info = _extract_quota_info(qe)
            with quota_lock:
                if not quota_event.is_set():
                    quota_info.update(q_info)
                    quota_event.set()
                    _locked_event("video_gen_waiting_for_quota", {
                        "scene_id": scene_id,
                        **q_info,
                    })

        def _generate_one(idx: int, item: Dict[str, Any]) -> Tuple[int, Optional[Dict[str, Any]], Optional[str], Optional[Exception]]:
            if quota_event.is_set():
                return idx, None, None, None

            scene = item["scene"]
            scene_id = item["scene_id"]
            out_clip_path = item["out_clip_path"]

            target: Dict[str, Any] = {}
            if engine.name == "ai_code":
                narration = scene.get("narration")
                if isinstance(narration, str) and narration.strip():
                    target["duration_s"] = estimate_ai_code_duration_s(narration)

            last_err: Optional[Exception] = None
            for attempt in range(1 + retries):
                if quota_event.is_set():
                    return idx, None, None, None
                try:
                    engine.generate(
                        scene=scene,
                        character=character,
                        out_path=out_clip_path,
                        target=target,
                    )

                    # Strictly probe with ffprobe/ffmpeg; never trust engine metadata
                    real_dur, real_w, real_h = probe_video(out_clip_path)

                    rel_path = str(out_clip_path.relative_to(task.run_dir)).replace("\\", "/")
                    clip_record: Dict[str, Any] = {
                        "scene_id": scene_id,
                        "path": rel_path,
                        "duration_s": real_dur,
                        "width": real_w,
                        "height": real_h,
                        "provider": engine.name,
                    }
                    event_data: Dict[str, Any] = {
                        "scene_id": scene_id,
                        "path": rel_path,
                        "duration_s": real_dur,
                        "width": real_w,
                        "height": real_h,
                        "attempt": attempt + 1,
                    }

                    timings = _read_scene_timings(scene_id)
                    if "llm_time_s" in timings:
                        clip_record["llm_time_s"] = timings["llm_time_s"]
                        event_data["llm_time_s"] = timings["llm_time_s"]
                    if "render_time_s" in timings:
                        clip_record["render_time_s"] = timings["render_time_s"]
                        event_data["render_time_s"] = timings["render_time_s"]

                    model_name = _read_scene_model(scene_id)
                    if model_name is not None:
                        clip_record["model"] = model_name
                        event_data["model"] = model_name

                    layout_info = _read_scene_layout(scene_id)
                    if layout_info is not None:
                        violations_after = layout_info.get("violations_after", [])
                        if not isinstance(violations_after, list):
                            violations_after = []
                        clip_record["layout_violations"] = list(violations_after)
                        clip_record["layout_check"] = layout_info
                        event_data["layout_violations"] = list(violations_after)
                        event_data["layout_check"] = layout_info

                    scene_notes = _read_scene_notes(scene_id)
                    if scene_notes:
                        clip_record["notes"] = list(scene_notes)
                        event_data["notes"] = list(scene_notes)

                    _locked_event("video_gen_clip_created", event_data)
                    return idx, clip_record, None, None
                except LLMQuotaExhaustedError as qe:
                    _record_quota_hit(qe, scene_id)
                    return idx, None, str(qe), qe
                except Exception as ex:
                    last_err = ex
                    _locked_event("video_gen_clip_attempt_failed", {
                        "scene_id": scene_id,
                        "attempt": attempt + 1,
                        "error": str(ex),
                    })

            err_msg = (
                f"Failed to generate clip for scene {scene_id} after "
                f"{1 + retries} attempts: {last_err}"
            )
            _locked_event("video_gen_failed", {
                "scene_id": scene_id,
                "error": err_msg,
            })
            return idx, None, err_msg, last_err

        use_parallel = (
            engine.name == "ai_code"
            and (os.cpu_count() or 1) >= 2
            and len(pending_items) > 1
        )
        if use_parallel:
            failures: List[Tuple[int, Any, str, Optional[Exception]]] = []
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
                future_map = {
                    executor.submit(_generate_one, idx, item): (idx, item)
                    for idx, item in pending_items
                }
                for fut in concurrent.futures.as_completed(future_map):
                    orig_idx, orig_item = future_map[fut]
                    r_idx, clip_record, err_msg, last_err = fut.result()
                    if clip_record is not None:
                        records_by_idx[r_idx] = clip_record
                    elif err_msg is not None or last_err is not None:
                        failures.append((orig_idx, orig_item["scene_id"], err_msg or "unknown error", last_err))
            if quota_event.is_set():
                return _quota_pause_result(quota_info)
            if failures:
                failures.sort(key=lambda x: x[0])
                _f_idx, failed_scene_id, err_msg, last_err = failures[0]
                return AgentResult(
                    status="failed",
                    error=err_msg,
                    summary=f"VideoGenAgent stopped at scene {failed_scene_id}: {last_err}",
                )
        else:
            for idx, item in pending_items:
                r_idx, clip_record, err_msg, last_err = _generate_one(idx, item)
                if quota_event.is_set():
                    return _quota_pause_result(quota_info)
                if clip_record is not None:
                    records_by_idx[r_idx] = clip_record
                else:
                    return AgentResult(
                        status="failed",
                        error=err_msg or f"Failed to generate clip for scene {item['scene_id']}",
                        summary=f"VideoGenAgent stopped at scene {item['scene_id']}: {last_err}",
                    )

        clips_records: List[Dict[str, Any]] = [
            records_by_idx[i] for i in range(len(scene_plan)) if i in records_by_idx
        ]

        # 5. Write output clips.json
        clips_data: Dict[str, Any] = {
            "engine": engine.name,
            "clips": clips_records,
        }
        if engine.name == "google_video":
            default_cost = round(
                sum(planned_durations) * effective_google_video_settings["google_video_cost_per_second_usd"],
                4,
            )
            spent_val = round(
                max(
                    float(getattr(engine, "spent_usd", 0.0)),
                    float(getattr(engine, "estimated_cost_usd", 0.0)),
                ),
                4,
            )
            if spent_val == 0.0 and getattr(engine, "accepted_or_attempted_requests", 0) == 0 and getattr(engine, "accepted_requests", 0) == 0:
                spent_val = default_cost if not hasattr(engine, "spent_usd") else 0.0
            clips_data["estimated_cost_usd"] = spent_val
            clips_data["spent_usd"] = spent_val
            resolved_model = (
                getattr(engine, "resolved_model", None)
                or effective_google_video_settings.get("google_video_model")
            )
            if resolved_model:
                clips_data["google_video_model"] = resolved_model
            clips_data["google_video_resolution"] = (
                getattr(engine, "resolution", None)
                or effective_google_video_settings.get("google_video_resolution")
            )

        output_file = self.write_output_json(task, "clips.json", clips_data)

        _safe_append_event(task.run_dir, "video_gen_completed", {
            "engine": engine.name,
            "clips_count": len(clips_records),
            "output_path": str(output_file),
        })

        return AgentResult(
            status="ok",
            outputs={"clips": str(output_file)},
            summary=f"Successfully generated {len(clips_records)} clips using engine '{engine.name}'",
        )
