"""Unified Streamlit 1.32.0 dashboard for the Autonomous IG Agent.

Run:  streamlit run dashboard/app.py --server.address localhost
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

# Ensure repo root is on sys.path for absolute imports
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from core.env import load_project_env

load_project_env()

import streamlit as st

from core.contracts import RunSpec
from core.llm.pricing import format_cost_usd
from core.pipeline import approve, publish, reject
from core.runfolder import create_run, get_run_dir, is_pid_alive, list_runs, load_run
from dashboard.helpers import (
    DEFAULT_ALLOWED_IMAGE_EXTS,
    DEFAULT_ALLOWED_VIDEO_EXTS,
    STAGE_ORDER,
    estimate_google_video_max_cost,
    extract_ai_suggestions,
    extract_plan_fields,
    format_ist_12h,
    get_publish_account_label,
    get_runs_dir,
    is_paid_video_engine,
    launch_background_worker,
    load_ai_settings_page,
    load_clip_metadata,
    load_json_file,
    needs_publish_recovery,
    read_worker_log_tail,
    resolve_effective_video_engine,
    resolve_final_video_path,
    safe_get_video_settings,
    save_plan_edits,
    save_uploaded_file,
    split_qc_checks,
    stage_badge,
    status_badge,
    strip_trailing_hashtags,
    translate_error_message,
    update_run_spec,
)

st.set_page_config(page_title="Autonomous IG Agent", page_icon="🎬", layout="wide")

ENGINE_DEFAULT_LABEL = "Use default (from AI Settings)"
ENGINE_CHOICES = [ENGINE_DEFAULT_LABEL, "ai_code", "google_video", "placeholder"]


def _render_google_video_cost_warning(effective_engine: str, video_settings: Dict[str, Any]) -> None:
    """Display the maximum possible cost warning before starting a google_video / veo run."""
    est = estimate_google_video_max_cost(video_settings)
    resolution = str(
        video_settings.get("google_video_resolution")
        or video_settings.get("resolution")
        or "720p"
    )
    if est["capped"]:
        summary = (
            f"Effective max estimate: **${est['effective_max_usd']:.2f}** "
            f"(capped by `cost_cap_usd` = **${est['cost_cap_usd']:.2f}**; "
            f"raw ceiling: ${est['raw_max_usd']:.2f})"
        )
    else:
        summary = (
            f"Effective max estimate: **${est['effective_max_usd']:.2f}** "
            f"(configured `cost_cap_usd`: **${est['cost_cap_usd']:.2f}**)"
        )
    st.warning(
        f"💰 **Paid Video Engine Active (`{effective_engine}`)** — "
        f"Maximum possible cost: {summary}\n\n"
        f"Calculation: `{est['formula']}` (max clips: {est['max_clips']}). "
        f"The **$0.07/s** rate applies to **720p** resolution (current setting: `{resolution}`)."
    )


def render_new_run_page() -> None:
    """Render the New Run creation page."""
    st.title("🎬 New Run")
    st.caption("Configure a content generation run and launch it in the background.")

    current_user_id = str(st.session_state.get("user_id") or "local").strip() or "local"
    video_settings = safe_get_video_settings(user_id=current_user_id)

    mode_label_map = {
        "generate — Generate from topic": "generate",
        "script — Use my exact script": "script",
        "character — Consistent character video": "character",
        "video — Use an existing video file": "video",
    }
    mode_label = st.selectbox(
        "Input Mode",
        options=list(mode_label_map.keys()),
        index=0,
        key="new_run_mode",
    )
    mode = mode_label_map[mode_label]

    col_plat, col_eng, col_voice = st.columns(3)
    with col_plat:
        platforms = st.multiselect(
            "Target Platforms",
            options=["instagram", "youtube"],
            default=["instagram"],
            key="new_run_platforms",
        )
    with col_eng:
        selected_engine_label = st.selectbox(
            "Video Engine Override",
            options=ENGINE_CHOICES,
            index=0,
            key="new_run_video_engine",
        )
    with col_voice:
        voice = st.text_input(
            "Voice",
            value="en-IN-PrabhatNeural",
            placeholder="e.g. en-IN-PrabhatNeural, en-IN-NeerjaNeural",
            key="new_run_voice",
        )

    video_engine_override: Optional[str] = (
        None if selected_engine_label == ENGINE_DEFAULT_LABEL else selected_engine_label
    )
    effective_engine = resolve_effective_video_engine(video_engine_override, video_settings)
    if selected_engine_label == ENGINE_DEFAULT_LABEL:
        st.caption(f"Resolved default engine from AI Settings: `{effective_engine}`")

    if mode != "video" and is_paid_video_engine(effective_engine):
        _render_google_video_cost_warning(effective_engine, video_settings)

    topic = ""
    script_text = ""
    character_text = ""
    character_upload = None
    video_upload = None

    if mode == "generate":
        topic = st.text_input(
            "Topic",
            placeholder="e.g. 3 productivity habits for software engineers",
            key="new_run_topic",
        )
    elif mode == "script":
        topic = st.text_input(
            "Topic (optional)",
            placeholder="Short label for this script",
            key="new_run_script_topic",
        )
        script_text = st.text_area(
            "Script",
            height=180,
            placeholder="Paste the exact narration script...",
            key="new_run_script_text",
        )
    elif mode == "character":
        topic = st.text_input(
            "Topic (optional)",
            placeholder="e.g. Explaining compound interest",
            key="new_run_char_topic",
        )
        character_text = st.text_area(
            "Character Description (required)",
            height=120,
            placeholder="Describe your character's appearance, outfit, and style...",
            key="new_run_char_text",
        )
        character_upload = st.file_uploader(
            "Character Reference Image (optional)",
            type=["png", "jpg", "jpeg", "webp"],
            help="Optional. If provided, this image is sent to `google_video`.",
            key="new_run_char_image",
        )
        st.caption("Reference image is optional — if provided, it is sent to `google_video`.")
    elif mode == "video":
        topic = st.text_input(
            "Topic / Video Description (optional)",
            placeholder="Describe the video to help generate a caption...",
            key="new_run_video_topic",
        )
        video_upload = st.file_uploader(
            "Existing Video File",
            type=["mp4", "mov", "mkv", "webm"],
            key="new_run_video_file",
        )

    launched_info = st.session_state.get("new_run_launched_info")
    start_disabled = bool(launched_info) or bool(st.session_state.get("new_run_launched", False))

    if launched_info:
        st.success(
            f"Run **`{launched_info['run_id']}`** created and started in the background "
            f"(PID {launched_info['pid']}). Logs are streaming to "
            f"`runs/{launched_info['run_id']}/worker.log`. "
            "Switch to **Runs & Approval** to monitor progress."
        )

    btn_col1, btn_col2 = st.columns([2, 2])
    with btn_col1:
        start_clicked = st.button(
            "🚀 Start Run",
            type="primary",
            disabled=start_disabled,
            key="new_run_submit",
        )
    with btn_col2:
        if start_disabled:
            if st.button("➕ Create Another Run", key="new_run_reset"):
                st.session_state.pop("new_run_launched_info", None)
                st.session_state["new_run_launched"] = False
                st.rerun()

    if start_clicked and not start_disabled:
        errors: List[str] = []
        if not platforms:
            errors.append("Select at least one target platform.")
        if mode == "generate" and not topic.strip():
            errors.append("Topic is required for `generate` mode.")
        elif mode == "script" and not script_text.strip():
            errors.append("Script text is required for `script` mode.")
        elif mode == "character" and not character_text.strip():
            errors.append("Character description is required for `character` mode.")
        elif mode == "video" and video_upload is None:
            errors.append("Upload a video file for `video` mode.")

        if errors:
            for msg in errors:
                st.error(msg)
            return

        runs_dir = get_runs_dir()
        extra: Dict[str, Any] = {}
        if voice.strip():
            extra["voice"] = voice.strip()

        spec = RunSpec(
            mode=mode,
            topic=topic.strip() or None,
            script=script_text.strip() or None,
            character_text=character_text.strip() or None,
            platforms=list(platforms),
            video_engine=video_engine_override,
            extra=extra,
        )

        try:
            run_id = create_run(spec, base_dir=runs_dir)

            spec_modified = False
            if character_upload is not None:
                saved_char = save_uploaded_file(
                    character_upload,
                    run_id=run_id,
                    base_dir=runs_dir,
                    allowed_extensions=DEFAULT_ALLOWED_IMAGE_EXTS,
                    default_ext=".png",
                )
                spec.character_image = str(saved_char)
                spec_modified = True

            if video_upload is not None:
                saved_video = save_uploaded_file(
                    video_upload,
                    run_id=run_id,
                    base_dir=runs_dir,
                    allowed_extensions=DEFAULT_ALLOWED_VIDEO_EXTS,
                    default_ext=".mp4",
                )
                spec.video_path = str(saved_video)
                spec_modified = True

            if spec_modified:
                update_run_spec(run_id, spec, base_dir=runs_dir)

            pid = launch_background_worker("execute", run_id, base_dir=runs_dir)
            launched_workers = dict(st.session_state.get("launched_worker_pids") or {})
            launched_workers[run_id] = pid
            st.session_state["launched_worker_pids"] = launched_workers
            st.session_state["new_run_launched"] = True
            st.session_state["new_run_launched_info"] = {"run_id": run_id, "pid": pid}
            st.session_state["selected_run_id"] = run_id
            st.rerun()
        except Exception as exc:
            st.error(translate_error_message(str(exc)))


def _format_stage_summary(run_data: Dict[str, Any]) -> str:
    stages = run_data.get("stages") if isinstance(run_data.get("stages"), dict) else {}
    parts = []
    for stage_name in STAGE_ORDER:
        st_val = stages.get(stage_name, {}).get("status", "pending")
        parts.append(f"{stage_badge(st_val)} {stage_name}")
    return " · ".join(parts)


def render_runs_page() -> None:
    """Render the Runs & Approval page."""
    st.title("📋 Runs & Approval")
    st.caption("Inspect pipeline runs, edit captions before approval, review QC checks, and publish safely.")

    runs_dir = get_runs_dir()
    col_info, col_refresh = st.columns([5, 1])
    with col_info:
        st.caption(f"Runs directory: `{runs_dir}` (timestamps shown in 12-hour IST)")
    with col_refresh:
        if st.button("🔄 Refresh", key="runs_refresh"):
            launched_workers = dict(st.session_state.get("launched_worker_pids") or {})
            for rid, lpid in list(launched_workers.items()):
                if not is_pid_alive(lpid):
                    launched_workers.pop(rid, None)
            st.session_state["launched_worker_pids"] = launched_workers
            st.rerun()

    runs = list_runs(base_dir=runs_dir)
    if not runs:
        st.info("No runs found yet. Start one on the **New Run** page.")
        return

    # Overview table
    table_rows = []
    for r in runs:
        spec_d = r.get("spec") if isinstance(r.get("spec"), dict) else {}
        topic_or_mode = (spec_d.get("topic") or "").strip() or f"[{spec_d.get('mode', 'generate')}]"
        err_text = translate_error_message(r.get("error") or r.get("interrupted_reason") or "")
        table_rows.append(
            {
                "Run ID": r.get("run_id", ""),
                "Status": status_badge(r.get("status")),
                "Topic / Mode": topic_or_mode,
                "Mode": spec_d.get("mode", "generate"),
                "Created (IST)": format_ist_12h(r.get("created_at")),
                "Stages": _format_stage_summary(r),
                "Error": err_text,
            }
        )
    st.dataframe(table_rows, use_container_width=True, hide_index=True)

    run_ids = [r.get("run_id", "") for r in runs if r.get("run_id")]
    run_map = {r["run_id"]: r for r in runs if r.get("run_id")}

    default_idx = 0
    remembered = st.session_state.get("selected_run_id")
    if remembered in run_ids:
        default_idx = run_ids.index(remembered)

    run_label_map: Dict[str, str] = {}
    run_labels: List[str] = []
    for rid in run_ids:
        topic_or_mode = (run_map[rid].get("spec") or {}).get("topic") or (run_map[rid].get("spec") or {}).get("mode", "")
        label = f"{rid} — {run_map[rid].get('status', '')} ({topic_or_mode})"
        run_label_map[label] = rid
        run_labels.append(label)

    selected_label = st.selectbox(
        "Select Run to Inspect",
        options=run_labels,
        index=default_idx,
        key="runs_select_run",
    )
    selected_run_id = run_label_map[selected_label]
    st.session_state["selected_run_id"] = selected_run_id

    run_data = run_map[selected_run_id]
    run_dir = get_run_dir(selected_run_id, base_dir=runs_dir)
    status = str(run_data.get("status") or "UNKNOWN").upper()
    spec_data = run_data.get("spec") if isinstance(run_data.get("spec"), dict) else {}
    platforms: List[str] = list(spec_data.get("platforms") or ["instagram"])
    worker_pid = run_data.get("worker_pid")
    worker_alive = is_pid_alive(worker_pid)
    launched_workers = st.session_state.get("launched_worker_pids")
    just_launched = isinstance(launched_workers, dict) and selected_run_id in launched_workers
    recovery_needed = needs_publish_recovery(run_data)

    st.markdown("---")
    st.subheader(f"Run `{selected_run_id}` — {status_badge(status)}")

    meta_c1, meta_c2, meta_c3, meta_c4 = st.columns(4)
    meta_c1.markdown(f"**Mode:** `{spec_data.get('mode', 'generate')}`")
    meta_c2.markdown(f"**Platforms:** `{', '.join(platforms)}`")
    meta_c3.markdown(f"**Created:** {format_ist_12h(run_data.get('created_at'))}")
    meta_c4.markdown(f"**Updated:** {format_ist_12h(run_data.get('updated_at'))}")

    # Stage progress badges
    stages = run_data.get("stages") if isinstance(run_data.get("stages"), dict) else {}
    stage_cols = st.columns(len(STAGE_ORDER))
    for col, stage_name in zip(stage_cols, STAGE_ORDER):
        entry = stages.get(stage_name, {})
        st_status = entry.get("status", "pending")
        col.markdown(f"**{stage_badge(st_status)} {stage_name}**\n\n`{st_status}`")
        if entry.get("error"):
            col.caption(translate_error_message(entry["error"]))

    run_error = run_data.get("error") or run_data.get("interrupted_reason")
    if run_error:
        st.error(translate_error_message(run_error))

    if status == "WAITING_FOR_QUOTA":
        reset_display = (
            str(run_data.get("quota_reset_ist") or "").strip()
            or format_ist_12h(run_data.get("quota_reset_at"))
        )
        if reset_display and reset_display != "—":
            st.warning(
                f"⏳ **Paused waiting for API quota.** "
                f"Quota resets around **{reset_display}**. "
                "Click **Resume** after the reset (or once you switch models or keys)."
            )
        else:
            st.warning(
                "⏳ **Paused waiting for API quota.** "
                "Click **Resume** after your quota resets (or once you switch models or keys)."
            )

    if recovery_needed:
        st.warning(
            "⚠️ **Check Instagram first — this publish may already be live.** "
            "Choose one of the recovery options below. "
            "**Resume**, **Approve**, **Dry-run publish**, and **Publish** stay disabled until resolved."
        )
        rec_c1, rec_c2 = st.columns(2)
        with rec_c1:
            st.markdown("#### It is on Instagram")
            rec_permalink = st.text_input(
                "Instagram link / permalink (required)",
                placeholder="https://www.instagram.com/reel/...",
                key=f"recovery_permalink_{selected_run_id}",
            )
            if st.button("✅ It is on Instagram", key=f"recovery_live_btn_{selected_run_id}"):
                if not rec_permalink.strip():
                    st.error("Please enter the Instagram link/permalink before marking as published.")
                else:
                    try:
                        from core.pipeline import resolve_publish_uncertain

                        resolve_publish_uncertain(
                            selected_run_id,
                            is_published=True,
                            permalink=rec_permalink.strip(),
                            base_dir=runs_dir,
                        )
                        st.success("Marked as published on Instagram.")
                        st.rerun()
                    except ImportError:
                        st.error("Publish recovery (`core.pipeline.resolve_publish_uncertain`) is not available yet.")
                    except Exception as exc:
                        st.error(translate_error_message(str(exc)))
        with rec_c2:
            st.markdown("#### It is not on Instagram")
            not_live_confirmed = st.checkbox(
                "I checked Instagram and confirm this post is NOT live",
                key=f"recovery_not_live_chk_{selected_run_id}",
            )
            if (
                st.button(
                    "↩️ It is not on Instagram",
                    disabled=not not_live_confirmed,
                    key=f"recovery_not_live_btn_{selected_run_id}",
                )
                and not_live_confirmed
            ):
                try:
                    from core.pipeline import resolve_publish_uncertain

                    resolve_publish_uncertain(
                        selected_run_id,
                        is_published=False,
                        confirmed_not_live=True,
                        base_dir=runs_dir,
                    )
                    st.success("Run returned to APPROVED. You can review and retry publishing.")
                    st.rerun()
                except ImportError:
                    st.error("Publish recovery (`core.pipeline.resolve_publish_uncertain`) is not available yet.")
                except Exception as exc:
                    st.error(translate_error_message(str(exc)))

    # Load plan, QC report, and posting result
    plan_data = load_json_file(run_dir / "content" / "plan.json")
    qc_report = load_json_file(run_dir / "qc" / "report.json")
    posting_result = load_json_file(run_dir / "posting" / "result.json")
    qc_passed = bool(qc_report.get("passed", False)) if qc_report else False

    # Video preview
    video_path = resolve_final_video_path(run_dir, run_data)
    if video_path is not None and video_path.is_file():
        st.markdown("### Final Video Preview")
        st.video(str(video_path))
    else:
        st.caption("No final video file available for preview yet.")

    # Per-scene model metadata from video_gen/clips.json
    clip_meta = load_clip_metadata(run_dir)
    if any(c.get("model") for c in clip_meta):
        st.markdown("#### Scene Models")
        for clip in clip_meta:
            model_label = clip["model"] or "unknown"
            line = f"Scene {clip['scene_id']}: `{model_label}`"
            violations = clip.get("layout_violations")
            if isinstance(violations, list) and violations:
                line += f" — layout violations: {len(violations)}"
            elif isinstance(violations, int) and violations > 0:
                line += f" — layout violations: {violations}"
            st.caption(line)
    clips_json = load_json_file(run_dir / "video_gen" / "clips.json")
    if "cost_usd" in clips_json:
        st.caption(f"Video generation cost: {format_cost_usd(clips_json.get('cost_usd'))}")

    # Pre-approval editable metadata
    st.markdown("### Content Metadata")
    plan_fields = extract_plan_fields(plan_data)
    editable_statuses = {"PENDING_APPROVAL", "APPROVED", "FAILED", "INTERRUPTED", "CREATED"}
    is_editable = status in editable_statuses

    if status == "APPROVED":
        st.info("Editing metadata on an APPROVED run will cancel the prior approval and re-run QC.")

    caption_val = st.text_area(
        "Caption (Instagram / default)",
        value=strip_trailing_hashtags(plan_fields["caption"]),
        height=120,
        disabled=not is_editable,
        key=f"edit_caption_{selected_run_id}",
    )
    hashtags_val = st.text_input(
        "Hashtags (space or comma separated)",
        value=plan_fields["hashtags_text"],
        disabled=not is_editable,
        key=f"edit_hashtags_{selected_run_id}",
    )
    yt_title_val = st.text_input(
        "YouTube Title",
        value=plan_fields["youtube_title"],
        disabled=not is_editable,
        key=f"edit_yt_title_{selected_run_id}",
    )
    yt_desc_val = st.text_area(
        "YouTube Description",
        value=plan_fields["youtube_description"],
        height=100,
        disabled=not is_editable,
        key=f"edit_yt_desc_{selected_run_id}",
    )

    if st.button(
        "💾 Save Edits & Re-run QC",
        disabled=not is_editable,
        key=f"save_edits_{selected_run_id}",
    ):
        try:
            edit_res = save_plan_edits(
                run_id=selected_run_id,
                caption=caption_val,
                hashtags_text=hashtags_val,
                youtube_title=yt_title_val,
                youtube_description=yt_desc_val,
                base_dir=runs_dir,
            )
            if edit_res.get("approval_invalidated"):
                st.warning("Previous approval was cancelled because the plan was edited. Please review QC and re-approve.")
            if edit_res.get("qc_report", {}).get("passed"):
                st.success("Plan saved and QC passed.")
            else:
                st.error("Plan saved, but QC failed. Fix blocker issues before approving.")
            st.rerun()
        except Exception as exc:
            st.error(translate_error_message(str(exc)))

    # QC Report section
    st.markdown("### QC Checks & AI Review")
    if not qc_report:
        st.caption("QC report has not been generated yet.")
    else:
        if qc_passed:
            st.success("QC Result: PASSED (all blocker checks passed)")
        else:
            st.error("QC Result: FAILED (one or more blocker checks failed)")

        blockers, warnings = split_qc_checks(qc_report)
        qc_col_b, qc_col_w = st.columns(2)
        with qc_col_b:
            st.markdown(f"#### Blockers ({len(blockers)})")
            if not blockers:
                st.caption("No blocker checks recorded.")
            for chk in blockers:
                icon = "✅" if chk.get("passed") else "❌"
                st.markdown(f"{icon} **`{chk.get('name', 'check')}`** — {chk.get('detail', '')}")

        with qc_col_w:
            st.markdown(f"#### Warnings ({len(warnings)})")
            if not warnings:
                st.caption("No warning checks recorded.")
            for chk in warnings:
                icon = "✅" if chk.get("passed") else "⚠️"
                st.markdown(f"{icon} **`{chk.get('name', 'check')}`** — {chk.get('detail', '')}")

        # Structured AI Review Suggestions
        suggestions = extract_ai_suggestions(qc_report)
        ai_review = qc_report.get("ai_review") if isinstance(qc_report.get("ai_review"), dict) else {}
        ai_error = ai_review.get("error")
        st.markdown("#### AI Review Suggestions")
        if suggestions:
            for item in suggestions:
                st.markdown(f"- **{item['area']}**: {item['suggestion']}")
        elif ai_error:
            st.caption(f"AI review unavailable: {translate_error_message(str(ai_error))}")
        else:
            st.caption("No advisory suggestions recorded.")

    # Actions
    st.markdown("### Actions")
    act_c1, act_c2, act_c3 = st.columns(3)

    approve_enabled = status == "PENDING_APPROVAL" and qc_passed and not recovery_needed
    with act_c1:
        if st.button(
            "✅ Approve",
            type="primary",
            disabled=not approve_enabled,
            key=f"approve_btn_{selected_run_id}",
        ):
            try:
                approve(selected_run_id, reviewer="dashboard_user", base_dir=runs_dir)
                st.success(f"Run `{selected_run_id}` approved.")
                st.rerun()
            except Exception as exc:
                st.error(translate_error_message(str(exc)))
        if status == "PENDING_APPROVAL" and not qc_passed:
            st.caption("Approve is disabled until QC passes.")

    resume_enabled = (
        status in {"FAILED", "INTERRUPTED", "CREATED", "WAITING_FOR_QUOTA"}
        and not worker_alive
        and not just_launched
        and not recovery_needed
    )
    with act_c2:
        if (
            st.button(
                "▶️ Resume",
                disabled=not resume_enabled,
                key=f"resume_btn_{selected_run_id}",
            )
            and resume_enabled
        ):
            try:
                pid = launch_background_worker("resume", selected_run_id, base_dir=runs_dir)
                updated_launched = dict(st.session_state.get("launched_worker_pids") or {})
                updated_launched[selected_run_id] = pid
                st.session_state["launched_worker_pids"] = updated_launched
                st.rerun()
            except Exception as exc:
                st.error(translate_error_message(str(exc)))
        if just_launched and status in {"FAILED", "INTERRUPTED", "CREATED", "WAITING_FOR_QUOTA"}:
            launched_pid = launched_workers[selected_run_id]
            st.info(
                f"Resume worker launched (PID {launched_pid}) — logging to `worker.log`. "
                "Click **Refresh** to check progress."
            )

    dry_run_enabled = (
        status == "APPROVED"
        and not worker_alive
        and not just_launched
        and not recovery_needed
    )
    with act_c3:
        if st.button(
            "🧪 Dry-run publish",
            disabled=not dry_run_enabled,
            key=f"dry_run_btn_{selected_run_id}",
        ):
            try:
                res = publish(selected_run_id, dry_run=True, base_dir=runs_dir)
                if res.status in ("ok", "skipped"):
                    st.success(f"Dry-run finished ({res.status}): {res.summary}")
                else:
                    st.error(translate_error_message(res.error or res.summary))
            except Exception as exc:
                st.error(translate_error_message(str(exc)))

    # Reject with required reason
    st.markdown("#### Reject Run")
    reject_disabled = status in {"COMPLETED", "PUBLISHING"} or recovery_needed
    reject_reason = st.text_input(
        "Rejection reason (required)",
        placeholder="Explain why this run should not be published...",
        disabled=reject_disabled,
        key=f"reject_reason_{selected_run_id}",
    )
    if st.button("⛔ Reject", disabled=reject_disabled, key=f"reject_btn_{selected_run_id}"):
        if not reject_reason.strip():
            st.error("Please enter a rejection reason before rejecting this run.")
        else:
            try:
                reject(selected_run_id, reason=reject_reason.strip(), reviewer="dashboard_user", base_dir=runs_dir)
                st.warning(f"Run `{selected_run_id}` rejected.")
                st.rerun()
            except Exception as exc:
                st.error(translate_error_message(str(exc)))

    # Safe Publish with second confirmation
    st.markdown("#### Publish")
    account_label = get_publish_account_label()
    platforms_label = ", ".join(platforms)
    confirm_state_key = f"publish_confirm_open_{selected_run_id}"
    confirm_check_key = f"publish_confirm_check_{selected_run_id}"

    if recovery_needed:
        st.button("📤 Publish", disabled=True, key=f"publish_btn_disabled_{selected_run_id}")
        st.caption("Publish is disabled until you resolve the recovery choice above.")
    elif status == "PUBLISHING" or (status == "APPROVED" and (worker_alive or just_launched)):
        st.warning(
            "⚠️ **Publishing in progress — check Instagram first before taking any action** "
            "to avoid posting a duplicate video. The Publish button is disabled while active."
        )
        st.button("📤 Publish", disabled=True, key=f"publish_btn_disabled_{selected_run_id}")
    elif status == "COMPLETED":
        st.success("This run has already been published.")
    elif status != "APPROVED":
        st.button("📤 Publish", disabled=True, key=f"publish_btn_disabled_{selected_run_id}")
        st.caption("Approve this run after QC passes to enable publishing.")
    else:
        if not st.session_state.get(confirm_state_key, False):
            if st.button("📤 Publish", type="primary", key=f"publish_btn_{selected_run_id}"):
                st.session_state[confirm_state_key] = True
                st.rerun()
        else:
            st.warning(
                f"⚠️ **Confirm live publish**: You are about to publish `{selected_run_id}` "
                f"to account **`{account_label}`** on target platform(s): **`{platforms_label}`**."
            )
            confirmed = st.checkbox(
                f"I confirm publishing to {account_label} on {platforms_label}",
                key=confirm_check_key,
            )
            p_col1, p_col2 = st.columns(2)
            with p_col1:
                if st.button(
                    "✅ Confirm Publish",
                    type="primary",
                    disabled=not confirmed,
                    key=f"confirm_publish_btn_{selected_run_id}",
                ):
                    try:
                        res = publish(selected_run_id, dry_run=False, base_dir=runs_dir)
                        st.session_state[confirm_state_key] = False
                        if res.status == "ok":
                            st.success(f"Published! {res.summary}")
                        elif res.status == "skipped":
                            st.warning(res.summary or "All target platforms were skipped.")
                        else:
                            st.error(translate_error_message(res.error or res.summary))
                        st.rerun()
                    except Exception as exc:
                        st.session_state[confirm_state_key] = False
                        st.error(translate_error_message(str(exc)))
            with p_col2:
                if st.button("Cancel", key=f"cancel_publish_btn_{selected_run_id}"):
                    st.session_state[confirm_state_key] = False
                    st.rerun()

    # Published Permalinks
    posts = posting_result.get("posts") if isinstance(posting_result.get("posts"), list) else []
    if posts:
        st.markdown("### Published Results & Permalinks")
        for post in posts:
            if not isinstance(post, dict):
                continue
            plat = post.get("platform", "unknown")
            p_status = post.get("status", "unknown")
            permalink = post.get("permalink")
            post_id = post.get("platform_post_id")
            p_err = post.get("error")
            if permalink:
                st.markdown(f"- **{plat}** (`{p_status}`): [{permalink}]({permalink})")
            elif p_err:
                st.markdown(f"- **{plat}** (`{p_status}`): {translate_error_message(str(p_err))}")
            else:
                extra_id = f" — ID `{post_id}`" if post_id else ""
                st.markdown(f"- **{plat}** (`{p_status}`){extra_id}")

    # Worker log viewer
    log_tail = read_worker_log_tail(run_dir)
    if log_tail:
        with st.expander("Worker Log (tail)", expanded=False):
            st.code(log_tail, language="text")


def main() -> None:
    st.sidebar.title("🎬 Autonomous IG Agent")
    page = st.sidebar.radio(
        "Navigation",
        options=["New Run", "Runs & Approval", "AI Settings"],
        key="sidebar_nav",
    )

    if page == "New Run":
        render_new_run_page()
    elif page == "Runs & Approval":
        render_runs_page()
    elif page == "AI Settings":
        load_ai_settings_page()


if __name__ == "__main__":
    main()
