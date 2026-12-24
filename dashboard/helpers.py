"""Helper utilities for the Streamlit dashboard."""
from __future__ import annotations

import json
import os
import re
import runpy
import subprocess
import sys
import tempfile
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple, Union

import yaml

from core.contracts import AgentTask, RunSpec
from core.runfolder import append_event, get_run_dir, is_pid_alive, load_run, save_run, update_stage_status

PROJECT_ROOT = Path(__file__).resolve().parent.parent
IST_TZ = timezone(timedelta(hours=5, minutes=30))
RUNS_DIR_ENV = "IG_AGENT_RUNS_DIR"

GOOGLE_VIDEO_DEFAULT_CLIP_S = 10.0
DEFAULT_ALLOWED_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp"}
DEFAULT_ALLOWED_VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".webm"}

STAGE_ORDER = ("content", "video_gen", "sync_merge", "qc", "posting")

STATUS_LABELS: Dict[str, str] = {
    "CREATED": "🟡 CREATED",
    "RUNNING": "🔵 RUNNING",
    "WAITING_FOR_QUOTA": "⏳ WAITING_FOR_QUOTA",
    "PENDING_APPROVAL": "🟠 PENDING_APPROVAL",
    "APPROVED": "🟢 APPROVED",
    "PUBLISHING": "🟣 PUBLISHING",
    "PUBLISH_UNCERTAIN": "⚠️ PUBLISH_UNCERTAIN",
    "COMPLETED": "✅ COMPLETED",
    "REJECTED": "⛔ REJECTED",
    "FAILED": "🔴 FAILED",
    "INTERRUPTED": "⚠️ INTERRUPTED",
}

STAGE_BADGES: Dict[str, str] = {
    "ok": "✅",
    "skipped": "⏭️",
    "running": "🔵",
    "failed": "🔴",
    "pending": "⚪",
}


def get_runs_dir() -> Path:
    """Return the active runs directory, honoring IG_AGENT_RUNS_DIR."""
    override = os.getenv(RUNS_DIR_ENV, "").strip()
    if override:
        return Path(override)
    return PROJECT_ROOT / "runs"


def format_ist_12h(value: Union[str, datetime, None]) -> str:
    """Format an ISO timestamp or datetime in 12-hour IST (e.g. '03:45 PM IST, 23 Dec 2026')."""
    if value is None:
        return "—"
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return "—"
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return raw
    elif isinstance(value, datetime):
        dt = value
    else:
        return str(value)

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    ist_dt = dt.astimezone(IST_TZ)
    return ist_dt.strftime("%I:%M %p IST, %d %b %Y")


def status_badge(status: Optional[str]) -> str:
    """Return a display badge string for a run status."""
    key = (status or "UNKNOWN").upper()
    return STATUS_LABELS.get(key, f"⚪ {key}")


def stage_badge(stage_status: Optional[str]) -> str:
    """Return a compact badge icon for a stage status."""
    key = (stage_status or "pending").lower()
    return STAGE_BADGES.get(key, "⚪")


def needs_publish_recovery(run_data: Dict[str, Any]) -> bool:
    """Return True if a run requires manual Instagram verification before proceeding.

    Matches `status == "PUBLISH_UNCERTAIN"` or `status == "PUBLISHING"` with a
    missing or dead worker PID.
    """
    status = str((run_data or {}).get("status") or "").upper()
    if status == "PUBLISH_UNCERTAIN":
        return True
    if status == "PUBLISHING":
        worker_pid = run_data.get("worker_pid")
        if worker_pid is None or not is_pid_alive(worker_pid):
            return True
    return False


def sanitize_extension(
    filename: Optional[str],
    allowed_extensions: Optional[Set[str]] = None,
    default_ext: str = ".bin",
) -> str:
    """Extract and sanitize a file extension without trusting the raw filename."""
    safe_default = default_ext if default_ext.startswith(".") else f".{default_ext}"
    if not filename:
        return safe_default.lower()

    # Use basename only so traversal segments are never inspected
    base_name = os.path.basename(str(filename).replace("\\", "/"))
    ext = Path(base_name).suffix.lower()
    if not re.fullmatch(r"\.[a-z0-9]{1,8}", ext):
        return safe_default.lower()

    if allowed_extensions:
        norm_allowed = {e.lower() if e.startswith(".") else f".{e.lower()}" for e in allowed_extensions}
        if ext not in norm_allowed:
            raise ValueError(
                f"Unsupported file extension '{ext}'. Allowed: {', '.join(sorted(norm_allowed))}"
            )
    return ext


def _read_upload_bytes(uploaded_file: Any) -> bytes:
    """Extract raw bytes from a Streamlit UploadedFile, file-like object, or bytes."""
    if isinstance(uploaded_file, (bytes, bytearray)):
        return bytes(uploaded_file)
    if hasattr(uploaded_file, "getvalue"):
        return bytes(uploaded_file.getvalue())
    if hasattr(uploaded_file, "getbuffer"):
        return bytes(uploaded_file.getbuffer())
    if hasattr(uploaded_file, "read"):
        pos = uploaded_file.tell() if hasattr(uploaded_file, "tell") else None
        data = uploaded_file.read()
        if pos is not None and hasattr(uploaded_file, "seek"):
            try:
                uploaded_file.seek(pos)
            except Exception:
                pass
        return bytes(data)
    raise TypeError("Unsupported uploaded file object")


def save_uploaded_file(
    uploaded_file: Any,
    run_id: str,
    base_dir: Union[str, Path] = "runs",
    allowed_extensions: Optional[Set[str]] = None,
    default_ext: str = ".bin",
    filename: Optional[str] = None,
) -> Path:
    """Save an uploaded file into runs/<run_id>/uploads/ under a generated UUID filename."""
    raw_name = filename if filename is not None else getattr(uploaded_file, "name", None)
    ext = sanitize_extension(raw_name, allowed_extensions=allowed_extensions, default_ext=default_ext)
    payload = _read_upload_bytes(uploaded_file)

    uploads_dir = get_run_dir(run_id, base_dir=base_dir) / "uploads"
    uploads_dir.mkdir(parents=True, exist_ok=True)

    target_name = f"upload_{uuid.uuid4().hex}{ext}"
    target_path = (uploads_dir / target_name).resolve()
    target_path.write_bytes(payload)
    return target_path


def update_run_spec(
    run_id: str,
    spec: RunSpec,
    base_dir: Union[str, Path] = "runs",
) -> None:
    """Persist an updated RunSpec to both spec.yaml and run.json atomically."""
    run_dir = get_run_dir(run_id, base_dir=base_dir)
    spec_path = run_dir / "spec.yaml"
    spec_dict = spec.to_dict()

    fd, tmp_name = tempfile.mkstemp(dir=run_dir, prefix="spec_", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            yaml.safe_dump(spec_dict, f, sort_keys=False)
        os.replace(tmp_name, spec_path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise

    meta = load_run(run_dir)
    meta["spec"] = spec_dict
    save_run(run_dir, meta)


def safe_get_video_settings(user_id: str = "local") -> Dict[str, Any]:
    """Load effective video settings safely with sensible fallbacks."""
    try:
        from core.settings.service import get_video_settings

        return dict(get_video_settings(user_id=user_id) or {})
    except Exception:
        return {
            "video_engine": "ai_code",
            "google_video_model": "gemini-omni-1.2-flash",
            "google_video_resolution": "720p",
            "google_video_max_clips": 8,
            "google_video_cost_per_second_usd": 0.07,
            "google_video_cost_cap_usd": 5.0,
        }


def resolve_effective_video_engine(
    selected_override: Optional[str],
    video_settings: Optional[Dict[str, Any]] = None,
    user_id: str = "local",
) -> str:
    """Resolve the active video engine from explicit run override or AI Settings default."""
    if selected_override and str(selected_override).strip():
        return str(selected_override).strip().lower()
    vs = video_settings if video_settings is not None else safe_get_video_settings(user_id=user_id)
    return str(vs.get("video_engine") or "ai_code").strip().lower()


def is_paid_video_engine(engine: Optional[str]) -> bool:
    """Return True when the video engine incurs per-clip/per-second API cost."""
    return (engine or "").strip().lower() in {"google_video", "veo"}


def estimate_google_video_max_cost(
    video_settings: Optional[Dict[str, Any]] = None,
    clip_duration_s: float = GOOGLE_VIDEO_DEFAULT_CLIP_S,
    user_id: str = "local",
) -> Dict[str, Any]:
    """Estimate maximum possible cost for google_video from video settings.

    Computes `max_clips * 10s * cost_per_second_usd` using the `google_video_*`
    keys returned by `core.settings.service.get_video_settings()` (falling back to
    short `max_clips`/`cost_per_second_usd`/`cost_cap_usd` or legacy `veo_*` keys).
    """
    vs = video_settings if video_settings is not None else safe_get_video_settings(user_id=user_id)

    raw_clips = vs.get("google_video_max_clips")
    if raw_clips is None:
        raw_clips = vs.get("max_clips")
    if raw_clips is None:
        raw_clips = vs.get("veo_max_clips", 8)
    max_clips = max(0, int(raw_clips))

    raw_cap = vs.get("google_video_cost_cap_usd")
    if raw_cap is None:
        raw_cap = vs.get("cost_cap_usd")
    if raw_cap is None:
        raw_cap = vs.get("veo_cost_cap_usd", 5.0)
    cost_cap_usd = max(0.0, float(raw_cap or 0.0))

    raw_per_sec = vs.get("google_video_cost_per_second_usd")
    if raw_per_sec is None:
        raw_per_sec = vs.get("cost_per_second_usd")
    raw_per_clip = vs.get("veo_cost_per_clip_usd")

    cost_per_second_usd: Optional[float] = None
    cost_per_clip_usd: Optional[float] = None

    if raw_per_sec is not None:
        cost_per_second_usd = max(0.0, float(raw_per_sec))
        raw_max_usd = round(max_clips * float(clip_duration_s) * cost_per_second_usd, 4)
        formula = f"{max_clips} clips × {clip_duration_s:g}s × ${cost_per_second_usd:.4f}/s"
    elif raw_per_clip is not None:
        cost_per_clip_usd = max(0.0, float(raw_per_clip))
        raw_max_usd = round(max_clips * cost_per_clip_usd, 4)
        formula = f"{max_clips} clips × ${cost_per_clip_usd:.2f}/clip"
    else:
        cost_per_second_usd = 0.07
        raw_max_usd = round(max_clips * float(clip_duration_s) * cost_per_second_usd, 4)
        formula = f"{max_clips} clips × {clip_duration_s:g}s × ${cost_per_second_usd:.4f}/s"

    capped = cost_cap_usd > 0.0 and raw_max_usd > cost_cap_usd
    effective_max_usd = round(min(raw_max_usd, cost_cap_usd) if cost_cap_usd > 0.0 else raw_max_usd, 4)

    return {
        "max_clips": max_clips,
        "clip_duration_s": float(clip_duration_s),
        "cost_per_second_usd": cost_per_second_usd,
        "cost_per_clip_usd": cost_per_clip_usd,
        "raw_max_usd": raw_max_usd,
        "cost_cap_usd": cost_cap_usd,
        "effective_max_usd": effective_max_usd,
        "capped": capped,
        "formula": formula,
    }


def translate_error_message(error: Optional[str]) -> str:
    """Translate technical pipeline errors into clear plain-language guidance with detail."""
    raw = (error or "").strip()
    if not raw:
        return ""
    low = raw.lower()

    if "sha256 mismatch" in low:
        return (
            "The caption or video changed after you approved this run, so publishing was blocked "
            f"for safety. Re-approve the run after reviewing. (Detail: {raw})"
        )
    if "stuck in publishing" in low:
        return (
            "Publishing did not finish cleanly. Check Instagram first to make sure the video "
            f"was not already posted before retrying. (Detail: {raw})"
        )
    if "no longer running" in low or "interrupted" in low:
        return (
            "The background worker stopped unexpectedly before finishing. Click Resume to pick up "
            f"where it left off. (Detail: {raw})"
        )
    if "meta_access_token" in low or "ig_user_id" in low or "missing credentials" in low:
        return (
            "Publishing credentials are missing or incomplete. Check your .env / AI Settings "
            f"before publishing. (Detail: {raw})"
        )
    if "cost cap" in low or "exceeds cap" in low:
        return (
            "Generation was stopped before making paid API calls because the estimated cost "
            f"exceeded your configured cap. (Detail: {raw})"
        )
    if "qc failed" in low or "qc report" in low:
        return (
            "Quality checks found blocker issues that must be fixed before approval. "
            f"Review the failing checks below. (Detail: {raw})"
        )
    if "api key" in low or "settings_master_key" in low or "unauthorized" in low or "401" in low:
        return (
            "An AI provider key is missing or rejected. Open AI Settings to verify your API key. "
            f"(Detail: {raw})"
        )
    return raw


def parse_hashtags(hashtags_text: str) -> List[str]:
    """Parse hashtags text (space/comma/newline separated) into deduped '#tag' list."""
    seen: Set[str] = set()
    result: List[str] = []
    for token in re.split(r"[\s,;]+", hashtags_text or ""):
        cleaned = token.strip()
        if not cleaned:
            continue
        if not cleaned.startswith("#"):
            cleaned = f"#{cleaned}"
        # Strip stray punctuation from edges while keeping # and word chars
        norm = "#" + cleaned.lstrip("#")
        if len(norm) <= 1:
            continue
        low = norm.lower()
        if low not in seen:
            seen.add(low)
            result.append(norm)
    return result


_HASHTAG_TOKEN_RE = re.compile(r"^#\w+$", re.UNICODE)


def _is_hashtag_only_line(line: str) -> bool:
    tokens = [t for t in re.split(r"[\s,;]+", line.strip()) if t]
    return bool(tokens) and all(_HASHTAG_TOKEN_RE.match(t) for t in tokens)


def strip_trailing_hashtags(caption: str) -> str:
    """Remove trailing hashtag-only lines and trailing #tag blocks cleanly.

    Inline hashtags in earlier sentences or followed by prose are preserved.
    """
    if not caption:
        return ""

    lines = caption.replace("\r\n", "\n").replace("\r", "\n").split("\n")

    # Drop trailing blank lines and trailing hashtag-only lines.
    while lines and (not lines[-1].strip() or _is_hashtag_only_line(lines[-1])):
        lines.pop()

    if not lines:
        return ""

    # Strip a trailing contiguous block of #tag tokens at the end of the final line.
    last_line = lines[-1].rstrip()
    trailing_match = re.search(r"(?:[\s,;]+#\w+)+\s*$", last_line, flags=re.UNICODE)
    if trailing_match:
        candidate = last_line[: trailing_match.start()].rstrip()
        if candidate:
            lines[-1] = candidate
        else:
            lines.pop()
            while lines and (not lines[-1].strip() or _is_hashtag_only_line(lines[-1])):
                lines.pop()

    return "\n".join(lines).rstrip()


def build_instagram_caption(caption_body: str, hashtags: List[str]) -> str:
    """Combine a clean caption body with exactly the deduped hashtags list."""
    clean_body = strip_trailing_hashtags(caption_body or "")
    deduped_tags = parse_hashtags(" ".join(str(t) for t in (hashtags or []) if str(t).strip()))
    tags_line = " ".join(deduped_tags)
    if clean_body and tags_line:
        return f"{clean_body}\n\n{tags_line}"
    return clean_body or tags_line


def load_json_file(path: Path) -> Dict[str, Any]:
    """Load a JSON object from disk, returning {} if missing or unreadable."""
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def load_clip_metadata(run_dir: Path) -> List[Dict[str, Any]]:
    """Load per-scene clip metadata (model, layout_violations) from video_gen/clips.json."""
    clips_data = load_json_file(run_dir / "video_gen" / "clips.json")
    raw_clips = clips_data.get("clips")
    if not isinstance(raw_clips, list):
        return []
    fallback_model = clips_data.get("google_video_model")
    result: List[Dict[str, Any]] = []
    for idx, clip in enumerate(raw_clips, start=1):
        if not isinstance(clip, dict):
            continue
        model = clip.get("model") or fallback_model
        result.append(
            {
                "scene_id": clip.get("scene_id", idx),
                "model": str(model).strip() if model else "",
                "provider": str(clip.get("provider") or clips_data.get("engine") or "").strip(),
                "duration_s": clip.get("duration_s"),
                "layout_violations": clip.get("layout_violations"),
            }
        )
    return result


def extract_plan_fields(plan_data: Dict[str, Any]) -> Dict[str, str]:
    """Extract editable caption, hashtags, and YouTube metadata from content/plan.json."""
    platform_text = plan_data.get("platform_text") if isinstance(plan_data.get("platform_text"), dict) else {}
    ig_data = platform_text.get("instagram") if isinstance(platform_text.get("instagram"), dict) else {}
    yt_data = platform_text.get("youtube") if isinstance(platform_text.get("youtube"), dict) else {}

    caption = ig_data.get("caption") if "caption" in ig_data else plan_data.get("caption", "")
    yt_title = yt_data.get("title") if "title" in yt_data else plan_data.get("title", "")
    yt_desc = yt_data.get("description") if "description" in yt_data else caption

    raw_tags = plan_data.get("hashtags", [])
    if isinstance(raw_tags, list):
        hashtags_text = " ".join(str(t).strip() for t in raw_tags if str(t).strip())
    elif isinstance(raw_tags, str):
        hashtags_text = raw_tags.strip()
    else:
        hashtags_text = ""

    return {
        "caption": str(caption or ""),
        "hashtags_text": hashtags_text,
        "youtube_title": str(yt_title or ""),
        "youtube_description": str(yt_desc or ""),
    }


def extract_ai_suggestions(qc_report: Dict[str, Any]) -> List[Dict[str, str]]:
    """Return structured ai_review.suggestions as [{'area': ..., 'suggestion': ...}, ...]."""
    ai_review = qc_report.get("ai_review")
    if not isinstance(ai_review, dict):
        return []
    raw = ai_review.get("suggestions", [])
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            raw = parsed if isinstance(parsed, list) else []
        except Exception:
            return []
    if not isinstance(raw, list):
        return []

    cleaned: List[Dict[str, str]] = []
    for item in raw:
        if isinstance(item, dict):
            area = str(item.get("area") or "general").strip()
            suggestion = str(item.get("suggestion") or "").strip()
            if suggestion:
                cleaned.append({"area": area, "suggestion": suggestion})
    return cleaned


def split_qc_checks(qc_report: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Split QC report checks into (blockers, warnings)."""
    checks = qc_report.get("checks", [])
    if not isinstance(checks, list):
        return [], []
    blockers: List[Dict[str, Any]] = []
    warnings: List[Dict[str, Any]] = []
    for c in checks:
        if not isinstance(c, dict):
            continue
        sev = str(c.get("severity", "warn")).lower()
        if sev == "blocker":
            blockers.append(c)
        else:
            warnings.append(c)
    return blockers, warnings


def resolve_final_video_path(run_dir: Path, run_meta: Dict[str, Any]) -> Optional[Path]:
    """Resolve the final mp4 file path for video preview if present on disk."""
    spec_data = run_meta.get("spec") if isinstance(run_meta.get("spec"), dict) else {}
    mode = str(spec_data.get("mode", "")).lower()

    candidates: List[Optional[str]] = []
    if mode == "video":
        candidates.append(spec_data.get("video_path"))
    else:
        sync_out = load_json_file(run_dir / "sync_merge" / "output.json")
        candidates.append(sync_out.get("video_path"))

    for raw in candidates:
        if not raw:
            continue
        p = Path(str(raw))
        for candidate in (p, run_dir / p, run_dir.parent / p, PROJECT_ROOT / p):
            if candidate.is_file():
                return candidate.resolve()
    return None


def get_publish_account_label() -> str:
    """Return a non-secret display label for the target publishing account."""
    for env_key in ("IG_USERNAME", "INSTAGRAM_ACCOUNT", "IG_USER_ID", "YOUTUBE_CHANNEL"):
        val = os.getenv(env_key, "").strip()
        if val:
            return val
    try:
        import database

        db_val = database.get_setting("IG_USER_ID")
        if db_val and str(db_val).strip():
            return str(db_val).strip()
    except Exception:
        pass
    return "configured account"


def _atomic_write_json(path: Path, data: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f"{path.stem}_", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def save_plan_edits(
    run_id: str,
    caption: str,
    hashtags_text: str,
    youtube_title: str,
    youtube_description: str,
    base_dir: Union[str, Path] = "runs",
) -> Dict[str, Any]:
    """Save pre-approval metadata edits, invalidate prior approval, and re-run QC.

    Updates content/plan.json (caption, Instagram caption, deduped hashtags list,
    and YouTube title/description). If the run was APPROVED, calls
    core.pipeline.invalidate_approval immediately so stale approval cannot publish.
    """
    from agents.qc.agent import QCAgent
    from core.pipeline import invalidate_approval

    run_dir = get_run_dir(run_id, base_dir=base_dir)
    run_meta = load_run(run_dir)
    was_approved = run_meta.get("status") == "APPROVED"

    plan_path = run_dir / "content" / "plan.json"
    plan_data = load_json_file(plan_path)
    deduped_tags = parse_hashtags(hashtags_text)
    clean_caption = strip_trailing_hashtags(caption)
    instagram_caption = build_instagram_caption(clean_caption, deduped_tags)

    plan_data["caption"] = clean_caption
    plan_data["hashtags"] = deduped_tags
    if youtube_title or "title" in plan_data:
        plan_data["title"] = youtube_title

    platform_text = plan_data.get("platform_text")
    if not isinstance(platform_text, dict):
        platform_text = {}
    ig_block = platform_text.get("instagram") if isinstance(platform_text.get("instagram"), dict) else {}
    ig_block["caption"] = instagram_caption
    platform_text["instagram"] = ig_block

    yt_block = platform_text.get("youtube") if isinstance(platform_text.get("youtube"), dict) else {}
    yt_block["title"] = youtube_title
    yt_block["description"] = youtube_description
    platform_text["youtube"] = yt_block

    plan_data["platform_text"] = platform_text
    _atomic_write_json(plan_path, plan_data)

    if was_approved:
        invalidate_approval(run_id, reason="Plan edited after approval", base_dir=base_dir)
        run_meta = load_run(run_dir)

    # Re-run QC against the updated plan.json
    spec = RunSpec.from_dict(run_meta.get("spec", {}))
    sync_outputs = run_meta.get("stages", {}).get("sync_merge", {}).get("outputs", {})
    qc_task = AgentTask(
        run_id=run_id,
        run_dir=str(run_dir),
        spec=spec,
        inputs={"sync_merge": sync_outputs} if sync_outputs else {},
    )
    qc_result = QCAgent().run(qc_task)

    update_stage_status(
        run_dir,
        "qc",
        qc_result.status,
        summary=qc_result.summary,
        error=qc_result.error or "",
        outputs=qc_result.outputs,
    )
    append_event(
        run_dir,
        "plan_edited",
        {
            "approval_invalidated": was_approved,
            "qc_status": qc_result.status,
            "hashtag_count": len(deduped_tags),
        },
    )

    qc_report = load_json_file(run_dir / "qc" / "report.json")
    return {
        "plan": plan_data,
        "qc_result": qc_result,
        "qc_report": qc_report,
        "approval_invalidated": was_approved,
    }


def launch_background_worker(
    command: str,
    run_id: str,
    base_dir: Union[str, Path] = "runs",
) -> int:
    """Spawn `python -m core.pipeline <command> <run_id>` in the background logging to worker.log."""
    if command not in ("execute", "resume"):
        raise ValueError(f"Unsupported background command: '{command}'")

    run_dir = get_run_dir(run_id, base_dir=base_dir)
    run_dir.mkdir(parents=True, exist_ok=True)
    log_path = run_dir / "worker.log"

    cmd = [sys.executable, "-m", "core.pipeline", command, run_id]
    with open(log_path, "ab") as log_fh:
        proc = subprocess.Popen(
            cmd,
            stdout=log_fh,
            stderr=subprocess.STDOUT,
            cwd=str(PROJECT_ROOT),
        )
    return int(proc.pid)


def read_worker_log_tail(run_dir: Path, max_lines: int = 80) -> str:
    """Read the last max_lines from runs/<run_id>/worker.log if present."""
    log_path = run_dir / "worker.log"
    if not log_path.is_file():
        return ""
    try:
        lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
        return "\n".join(lines[-max_lines:])
    except Exception:
        return ""


def load_ai_settings_page(script_path: Optional[Path] = None) -> None:
    """Embed dashboard/ai_settings.py verbatim by temporarily making st.set_page_config a no-op."""
    import streamlit as st

    target = Path(script_path) if script_path is not None else (Path(__file__).parent / "ai_settings.py")
    original_set_page_config = st.set_page_config
    st.set_page_config = lambda *args, **kwargs: None  # type: ignore[assignment]
    try:
        runpy.run_path(str(target), run_name="__main__")
    finally:
        st.set_page_config = original_set_page_config
