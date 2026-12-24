"""Pipeline orchestrator for multi-agent execution, approval integrity, and safe publishing."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

from core.contracts import AgentError, AgentResult, AgentTask, RunSpec
from core.env import PROJECT_ROOT, load_project_env
from core.registry import get_agent
from core.runfolder import (
    RunLock,
    RunLockError,
    append_event,
    assert_run_owner,
    clear_worker,
    create_run as _rf_create_run,
    detect_interrupted,
    get_default_runs_dir,
    get_run_dir,
    is_pid_alive,
    list_runs as _rf_list_runs,
    load_run,
    record_worker_heartbeat,
    record_worker_start,
    save_run,
    update_stage_status,
)


def create_run(
    spec: RunSpec,
    base_dir: Optional[Union[str, Path]] = None,
    user_id: Optional[str] = None,
) -> str:
    """Create a new run owned by user_id (or spec.user_id, defaulting to 'local')."""
    if user_id is not None:
        spec.user_id = (user_id or "").strip() or "local"
    else:
        spec.user_id = (getattr(spec, "user_id", None) or "").strip() or "local"
    return _rf_create_run(spec, base_dir=base_dir)


def list_runs(
    base_dir: Optional[Union[str, Path]] = None,
    user_id: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """List runs sorted newest-first, optionally filtered to user_id."""
    return _rf_list_runs(base_dir=base_dir, user_id=user_id)


def sha256_file(path: Union[str, Path]) -> str:
    """Compute hex SHA-256 digest of a file."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _resolve_final_video_path(run_dir: Path, spec: RunSpec) -> Optional[Path]:
    """Locate the final video file for a run if available."""
    if spec.mode.lower() == "video" and spec.video_path:
        vp = Path(spec.video_path)
        if vp.is_absolute():
            return vp
        if (run_dir / vp).exists():
            return run_dir / vp
        if (PROJECT_ROOT / vp).exists():
            return PROJECT_ROOT / vp
        return vp

    sync_out = run_dir / "sync_merge" / "output.json"
    if not sync_out.exists():
        return None
    try:
        with open(sync_out, "r", encoding="utf-8") as f:
            data = json.load(f)
        rel = data.get("video_path")
        if not rel:
            return None
        vp = Path(rel)
        if vp.is_absolute():
            return vp
        if (run_dir / vp).exists():
            return run_dir / vp
        if (run_dir.parent / vp).exists():
            return run_dir.parent / vp
        if (PROJECT_ROOT / vp).exists():
            return PROJECT_ROOT / vp
        return run_dir / vp
    except Exception:
        return None


def _get_stage_sequence(spec: RunSpec) -> List[str]:
    if spec.mode.lower() == "video":
        return ["content", "qc"]
    return ["content", "video_gen", "sync_merge", "qc"]


def _execute_stages(
    run_id: str,
    run_dir: Path,
    spec: RunSpec,
    stages: List[str],
    inputs: Dict[str, Any],
    user_id: str = "local",
) -> str:
    """Execute given stages sequentially, updating run.json and halting on failure, quota wait, or QC."""
    is_video_mode = spec.mode.lower() == "video"
    owner = (user_id or "").strip() or "local"

    # Mark skipped stages in video mode if not already marked
    if is_video_mode:
        meta = load_run(run_dir)
        for skipped_stage in ("video_gen", "sync_merge"):
            if meta.get("stages", {}).get(skipped_stage, {}).get("status") not in ("skipped", "ok"):
                update_stage_status(
                    run_dir,
                    skipped_stage,
                    "skipped",
                    summary="Skipped due to video mode",
                )

    for stage_name in stages:
        record_worker_heartbeat(run_dir)
        update_stage_status(run_dir, stage_name, "running", error="")
        try:
            agent = get_agent(stage_name)
        except Exception as e:
            err_msg = f"Failed to acquire agent '{stage_name}': {e}"
            update_stage_status(run_dir, stage_name, "failed", error=err_msg)
            _mark_run_failed(run_dir, err_msg)
            return run_id

        task = AgentTask(
            run_id=run_id,
            run_dir=str(run_dir),
            spec=spec,
            inputs=dict(inputs),
            user_id=owner,
        )

        try:
            result = agent.run(task)
        except Exception as e:
            err_msg = f"Agent '{stage_name}' crashed: {e}"
            update_stage_status(run_dir, stage_name, "failed", error=err_msg)
            _mark_run_failed(run_dir, err_msg)
            return run_id

        if result.status == "waiting_for_quota":
            meta_info = result.meta or {}
            quota_reset_at = meta_info.get("quota_reset_at")
            quota_reset_ist = meta_info.get("quota_reset_ist")
            update_stage_status(
                run_dir,
                stage_name,
                "waiting_for_quota",
                summary=result.summary,
                error=result.error or "",
                outputs=result.outputs,
            )
            run_meta = load_run(run_dir)
            run_meta["status"] = "WAITING_FOR_QUOTA"
            if quota_reset_at is not None:
                run_meta["quota_reset_at"] = quota_reset_at
            if quota_reset_ist is not None:
                run_meta["quota_reset_ist"] = quota_reset_ist
            if result.error:
                run_meta["error"] = result.error
            else:
                run_meta.pop("error", None)
            run_meta.pop("interrupted_reason", None)
            save_run(run_dir, run_meta)
            append_event(
                run_dir,
                "run_waiting_for_quota",
                {
                    "stage": stage_name,
                    "summary": result.summary,
                    "quota_reset_at": quota_reset_at,
                    "quota_reset_ist": quota_reset_ist,
                    "error": result.error,
                },
            )
            return run_id
        elif result.status == "failed":
            err_msg = result.error or f"Agent '{stage_name}' reported failure"
            update_stage_status(
                run_dir,
                stage_name,
                "failed",
                summary=result.summary,
                error=err_msg,
                outputs=result.outputs,
            )
            _mark_run_failed(run_dir, err_msg)
            return run_id
        elif result.status == "skipped":
            update_stage_status(
                run_dir,
                stage_name,
                "skipped",
                summary=result.summary,
                outputs=result.outputs,
            )
        else:
            update_stage_status(
                run_dir,
                stage_name,
                "ok",
                summary=result.summary,
                error="",
                outputs=result.outputs,
            )
            inputs[stage_name] = result.outputs

    # Evaluate QC outcome before marking PENDING_APPROVAL
    run_meta = load_run(run_dir)
    qc_entry = run_meta.get("stages", {}).get("qc", {})
    if qc_entry.get("status") != "ok":
        _mark_run_failed(run_dir, "QC stage did not pass successfully")
        return run_id

    qc_report_path = run_dir / "qc" / "report.json"
    if qc_report_path.exists():
        try:
            with open(qc_report_path, "r", encoding="utf-8") as f:
                report_data = json.load(f)
                if not report_data.get("passed", False):
                    _mark_run_failed(run_dir, "QC report indicated failure")
                    return run_id
        except Exception as e:
            _mark_run_failed(run_dir, f"Failed to parse QC report: {e}")
            return run_id

    run_meta["status"] = "PENDING_APPROVAL"
    run_meta.pop("error", None)
    run_meta.pop("interrupted_reason", None)
    run_meta.pop("quota_reset_at", None)
    run_meta.pop("quota_reset_ist", None)
    save_run(run_dir, run_meta)
    append_event(run_dir, "pending_approval", {"message": "Pipeline halted for human review."})
    return run_id


def _write_json_atomic(path: Path, payload: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f"{path.stem}_", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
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


def execute_run(
    run_id: str,
    base_dir: Optional[Union[str, Path]] = None,
    user_id: str = "local",
) -> str:
    """Execute a created run from the first stage through QC, halting at PENDING_APPROVAL."""
    run_dir = get_run_dir(run_id, base_dir=base_dir)
    if not (run_dir / "run.json").exists():
        raise FileNotFoundError(f"Run metadata not found at {run_dir / 'run.json'}")

    assert_run_owner(load_run(run_dir), user_id)

    with RunLock(run_dir, operation="execute"):
        run_meta = detect_interrupted(load_run(run_dir))
        run_owner = assert_run_owner(run_meta, user_id)

        status = run_meta.get("status")
        if status == "PUBLISH_UNCERTAIN":
            raise RuntimeError(
                f"Cannot execute run '{run_id}': status is 'PUBLISH_UNCERTAIN'. "
                "Check Instagram first before retrying or resolving this run."
            )
        if status == "RUNNING":
            raise RuntimeError(
                f"Cannot execute run '{run_id}': worker is currently RUNNING."
            )
        if status in ("COMPLETED", "APPROVED", "REJECTED", "PUBLISHING"):
            raise RuntimeError(f"Cannot execute run '{run_id}': status is '{status}'.")

        spec = RunSpec.from_dict(run_meta.get("spec", {}))
        spec.user_id = run_owner
        stages = _get_stage_sequence(spec)

        run_meta["status"] = "RUNNING"
        run_meta.pop("error", None)
        run_meta.pop("interrupted_reason", None)
        run_meta.pop("quota_reset_at", None)
        run_meta.pop("quota_reset_ist", None)
        save_run(run_dir, run_meta)
        record_worker_start(run_dir)
        append_event(run_dir, "run_started", {"stages": stages, "user_id": run_owner})

        try:
            return _execute_stages(run_id, run_dir, spec, stages, inputs={}, user_id=run_owner)
        finally:
            clear_worker(run_dir)


def resume_run(
    run_id: str,
    base_dir: Optional[Union[str, Path]] = None,
    user_id: str = "local",
) -> str:
    """Resume a run from the first stage that is not ok/skipped, reusing finished outputs."""
    run_dir = get_run_dir(run_id, base_dir=base_dir)
    if not (run_dir / "run.json").exists():
        raise FileNotFoundError(f"Run metadata not found at {run_dir / 'run.json'}")

    assert_run_owner(load_run(run_dir), user_id)

    with RunLock(run_dir, operation="resume"):
        run_meta = detect_interrupted(load_run(run_dir))
        run_owner = assert_run_owner(run_meta, user_id)

        status = run_meta.get("status")
        if status == "PUBLISH_UNCERTAIN":
            raise RuntimeError(
                f"Cannot resume run '{run_id}': status is 'PUBLISH_UNCERTAIN'. "
                "Check Instagram first before retrying or resolving this run."
            )
        if status in ("COMPLETED", "APPROVED", "REJECTED", "PUBLISHING"):
            raise RuntimeError(f"Cannot resume run '{run_id}': status is '{status}'.")
        if status == "RUNNING":
            raise RuntimeError(f"Cannot resume run '{run_id}': worker is currently RUNNING.")

        spec = RunSpec.from_dict(run_meta.get("spec", {}))
        spec.user_id = run_owner
        all_stages = _get_stage_sequence(spec)
        stage_states = run_meta.get("stages", {})

        inputs: Dict[str, Any] = {}
        remaining_stages: List[str] = []
        found_incomplete = False

        for stage_name in all_stages:
            entry = stage_states.get(stage_name, {})
            st = entry.get("status", "pending")
            if not found_incomplete and st in ("ok", "skipped"):
                if st == "ok" and entry.get("outputs"):
                    inputs[stage_name] = entry["outputs"]
                continue
            found_incomplete = True
            remaining_stages.append(stage_name)

        if not remaining_stages:
            # All pre-approval stages are already ok/skipped; verify QC and re-enter PENDING_APPROVAL.
            qc_entry = stage_states.get("qc", {})
            if qc_entry.get("status") == "ok":
                qc_report_path = run_dir / "qc" / "report.json"
                if qc_report_path.exists():
                    with open(qc_report_path, "r", encoding="utf-8") as f:
                        if not json.load(f).get("passed", False):
                            remaining_stages = ["qc"]
                if not remaining_stages:
                    run_meta["status"] = "PENDING_APPROVAL"
                    run_meta.pop("quota_reset_at", None)
                    run_meta.pop("quota_reset_ist", None)
                    save_run(run_dir, run_meta)
                    return run_id
            else:
                remaining_stages = ["qc"]

        run_meta["status"] = "RUNNING"
        run_meta.pop("error", None)
        run_meta.pop("interrupted_reason", None)
        run_meta.pop("quota_reset_at", None)
        run_meta.pop("quota_reset_ist", None)
        save_run(run_dir, run_meta)
        record_worker_start(run_dir)
        append_event(
            run_dir,
            "run_resumed",
            {"from_stage": remaining_stages[0], "remaining": remaining_stages, "user_id": run_owner},
        )

        try:
            return _execute_stages(run_id, run_dir, spec, remaining_stages, inputs=inputs, user_id=run_owner)
        finally:
            clear_worker(run_dir)


def run_pipeline(
    spec: RunSpec,
    base_dir: Optional[Union[str, Path]] = None,
    run_id: Optional[str] = None,
    user_id: Optional[str] = None,
) -> str:
    """Create (if needed) and execute a run up to human approval (PENDING_APPROVAL)."""
    effective_user_id = (
        (user_id or "").strip() or "local"
        if user_id is not None
        else ((getattr(spec, "user_id", None) or "").strip() or "local")
    )
    if run_id is None:
        run_id = create_run(spec, base_dir=base_dir, user_id=effective_user_id)
    return execute_run(run_id, base_dir=base_dir, user_id=effective_user_id)


def _mark_run_failed(run_dir: Path, error_message: str) -> None:
    data = load_run(run_dir)
    data["status"] = "FAILED"
    data["error"] = error_message
    save_run(run_dir, data)
    append_event(run_dir, "run_failed", {"error": error_message})


def approve(
    run_id: str,
    reviewer: str = "human",
    notes: str = "",
    base_dir: Optional[Union[str, Path]] = None,
    user_id: str = "local",
) -> Dict[str, Any]:
    """Approve a run awaiting review and write approval.json with SHA-256 digests."""
    run_dir = get_run_dir(run_id, base_dir=base_dir)
    run_meta = detect_interrupted(load_run(run_dir))
    assert_run_owner(run_meta, user_id)

    current_status = run_meta.get("status")
    if current_status == "PUBLISH_UNCERTAIN":
        raise RuntimeError(
            f"Cannot approve run '{run_id}': status is 'PUBLISH_UNCERTAIN'. "
            "Check Instagram first before retrying or resolving this run."
        )
    if current_status != "PENDING_APPROVAL":
        raise RuntimeError(
            f"Cannot approve run '{run_id}': status is '{current_status}', expected 'PENDING_APPROVAL'."
        )

    qc_stage = run_meta.get("stages", {}).get("qc", {})
    if qc_stage.get("status") != "ok":
        raise RuntimeError(
            f"Cannot approve run '{run_id}': QC stage status is '{qc_stage.get('status')}', expected 'ok'."
        )
    qc_report = run_dir / "qc" / "report.json"
    if qc_report.exists():
        with open(qc_report, "r", encoding="utf-8") as f:
            if not json.load(f).get("passed", False):
                raise RuntimeError(f"Cannot approve run '{run_id}': QC report did not pass.")

    spec = RunSpec.from_dict(run_meta.get("spec", {}))
    plan_path = run_dir / "content" / "plan.json"
    plan_sha256 = sha256_file(plan_path) if plan_path.exists() else None

    video_path = _resolve_final_video_path(run_dir, spec)
    video_sha256 = sha256_file(video_path) if (video_path and video_path.exists()) else None

    now_utc = datetime.now(timezone.utc).isoformat()
    approval_data = {
        "approved": True,
        "reviewer": reviewer,
        "notes": notes,
        "timestamp": now_utc,
        "plan_sha256": plan_sha256,
        "video_sha256": video_sha256,
        "video_path": str(video_path) if video_path else None,
    }

    approval_path = run_dir / "approval.json"
    with open(approval_path, "w", encoding="utf-8") as f:
        json.dump(approval_data, f, indent=2)

    run_meta["status"] = "APPROVED"
    run_meta.pop("error", None)
    save_run(run_dir, run_meta)
    append_event(run_dir, "approved", approval_data)

    return approval_data


def invalidate_approval(
    run_id: str,
    reason: str = "Artifact edited after approval",
    base_dir: Optional[Union[str, Path]] = None,
    user_id: str = "local",
) -> None:
    """Cancel an existing approval and return an APPROVED run to PENDING_APPROVAL."""
    run_dir = get_run_dir(run_id, base_dir=base_dir)
    run_meta = load_run(run_dir)
    assert_run_owner(run_meta, user_id)

    approval_path = run_dir / "approval.json"
    if approval_path.exists():
        try:
            with open(approval_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            data = {}
        data["approved"] = False
        data["invalidated_reason"] = reason
        data["invalidated_at"] = datetime.now(timezone.utc).isoformat()
        with open(approval_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)

    if run_meta.get("status") == "APPROVED":
        run_meta["status"] = "PENDING_APPROVAL"
        save_run(run_dir, run_meta)

    append_event(run_dir, "approval_invalidated", {"reason": reason})


def reject(
    run_id: str,
    reason: str,
    reviewer: str = "human",
    base_dir: Optional[Union[str, Path]] = None,
    user_id: str = "local",
) -> Dict[str, Any]:
    """Reject a run. A REJECTED run can never be published."""
    clean_reason = (reason or "").strip()
    if not clean_reason:
        raise ValueError("Rejection reason is required.")

    run_dir = get_run_dir(run_id, base_dir=base_dir)
    run_meta = detect_interrupted(load_run(run_dir))
    assert_run_owner(run_meta, user_id)

    current_status = run_meta.get("status")
    if current_status in ("COMPLETED", "PUBLISHING"):
        raise RuntimeError(f"Cannot reject run '{run_id}': status is '{current_status}'.")

    now_utc = datetime.now(timezone.utc).isoformat()
    rejection_data = {
        "rejected": True,
        "reason": clean_reason,
        "reviewer": reviewer,
        "timestamp": now_utc,
    }
    rejection_path = run_dir / "rejection.json"
    with open(rejection_path, "w", encoding="utf-8") as f:
        json.dump(rejection_data, f, indent=2)

    # Ensure any prior approval is revoked
    approval_path = run_dir / "approval.json"
    if approval_path.exists():
        invalidate_approval(run_id, reason=f"Rejected: {clean_reason}", base_dir=base_dir, user_id=user_id)
        run_meta = load_run(run_dir)

    run_meta["status"] = "REJECTED"
    run_meta["error"] = f"Rejected: {clean_reason}"
    save_run(run_dir, run_meta)
    append_event(run_dir, "rejected", rejection_data)

    return rejection_data


def _verify_approval_hashes(run_dir: Path, spec: RunSpec, approval_data: Dict[str, Any], run_id: str) -> None:
    expected_plan_hash = approval_data.get("plan_sha256")
    if expected_plan_hash:
        plan_path = run_dir / "content" / "plan.json"
        if not plan_path.exists():
            raise RuntimeError(
                f"Publish refused for run '{run_id}': content/plan.json missing since approval."
            )
        actual_plan_hash = sha256_file(plan_path)
        if actual_plan_hash != expected_plan_hash:
            raise RuntimeError(
                f"Publish refused for run '{run_id}': content/plan.json changed since approval (sha256 mismatch)."
            )

    expected_video_hash = approval_data.get("video_sha256")
    if expected_video_hash:
        video_path = _resolve_final_video_path(run_dir, spec)
        if video_path is None or not video_path.exists():
            recorded = approval_data.get("video_path")
            if recorded and Path(recorded).exists():
                video_path = Path(recorded)
            else:
                raise RuntimeError(
                    f"Publish refused for run '{run_id}': final video missing since approval."
                )
        actual_video_hash = sha256_file(video_path)
        if actual_video_hash != expected_video_hash:
            raise RuntimeError(
                f"Publish refused for run '{run_id}': final video changed since approval (sha256 mismatch)."
            )


def publish(
    run_id: str,
    dry_run: bool = False,
    confirm_retry_publishing: bool = False,
    base_dir: Optional[Union[str, Path]] = None,
    user_id: str = "local",
) -> AgentResult:
    """Execute the posting agent for an approved run.

    Safety guarantees:
    - Refuses cross-user access when run owner does not match user_id.
    - Refuses REJECTED, COMPLETED, PUBLISH_UNCERTAIN, or unconfirmed PUBLISHING runs.
    - Refuses dry_run while status is PUBLISHING or PUBLISH_UNCERTAIN.
    - Acquires exclusive RunLock before running or mutating state.
    - Requires valid approval.json and matching SHA-256 hashes for plan.json and final video.
    - Requires QC stage ok and report passed.
    - Dry run always returns status to APPROVED and logs a dry_run event.
    - COMPLETED is set only when >= 1 platform is 'published' and 0 failed/unknown.
    - Any post with status 'unknown' transitions run to PUBLISH_UNCERTAIN.
    - If every platform was skipped, returns status to APPROVED with a clear message.
    """
    run_dir = get_run_dir(run_id, base_dir=base_dir)
    if not (run_dir / "run.json").exists():
        raise FileNotFoundError(f"Run metadata not found at {run_dir / 'run.json'}")

    assert_run_owner(load_run(run_dir), user_id)

    with RunLock(run_dir, operation="publish_dry_run" if dry_run else "publish"):
        run_meta = detect_interrupted(load_run(run_dir))
        run_owner = assert_run_owner(run_meta, user_id)
        current_status = run_meta.get("status")

        # 1. Status safety guards
        if current_status == "REJECTED":
            raise RuntimeError(f"Publish refused for run '{run_id}': run is REJECTED.")
        if current_status == "COMPLETED":
            raise RuntimeError(f"Publish refused for run '{run_id}': run is already COMPLETED.")
        if current_status == "PUBLISH_UNCERTAIN":
            raise RuntimeError(
                f"Publish refused for run '{run_id}': status is PUBLISH_UNCERTAIN. "
                "Check Instagram first before retrying, then resolve this run explicitly."
            )
        if current_status == "PUBLISHING":
            if dry_run:
                raise RuntimeError(
                    f"Publish refused for run '{run_id}': dry run is not allowed while run is in PUBLISHING. "
                    "Check Instagram first to avoid a double post."
                )
            if not confirm_retry_publishing:
                raise RuntimeError(
                    f"Publish refused for run '{run_id}': run is stuck in PUBLISHING "
                    "(may have crashed mid-publish). Check Instagram first to avoid a double post, "
                    "then retry with explicit confirm_retry_publishing=True / --confirm-retry-publishing."
                )
            append_event(run_dir, "publish_retry_confirmed", {"dry_run": dry_run})

        # 2. Enforce approval verification
        approval_path = run_dir / "approval.json"
        if not approval_path.exists():
            raise RuntimeError(
                f"Publish refused for run '{run_id}': approval.json not found."
            )

        with open(approval_path, "r", encoding="utf-8") as f:
            approval_data = json.load(f)
        if not approval_data.get("approved"):
            raise RuntimeError(
                f"Publish refused for run '{run_id}': approval.json does not indicate approval."
            )

        # 3. Verify SHA-256 integrity of plan.json and final video
        spec = RunSpec.from_dict(run_meta.get("spec", {}))
        spec.user_id = run_owner
        _verify_approval_hashes(run_dir, spec, approval_data, run_id)

        # 4. Enforce QC passed verification
        qc_stage = run_meta.get("stages", {}).get("qc", {})
        if qc_stage.get("status") != "ok":
            raise RuntimeError(
                f"Publish refused for run '{run_id}': QC stage status is '{qc_stage.get('status')}', expected 'ok'."
            )

        qc_report = run_dir / "qc" / "report.json"
        if qc_report.exists():
            with open(qc_report, "r", encoding="utf-8") as f:
                qc_data = json.load(f)
                if not qc_data.get("passed", False):
                    raise RuntimeError(
                        f"Publish refused for run '{run_id}': QC report failed."
                    )

        # 5. Transition to PUBLISHING (or keep APPROVED tracked during dry_run)
        if not dry_run:
            run_meta["status"] = "PUBLISHING"
            run_meta.pop("error", None)
            save_run(run_dir, run_meta)
            record_worker_start(run_dir)
            update_stage_status(run_dir, "posting", "running", error="")
        else:
            append_event(run_dir, "dry_run_started", {"run_id": run_id})

        posting_agent = get_agent("posting")
        spec_for_posting = RunSpec.from_dict(spec.to_dict())
        spec_for_posting.user_id = run_owner
        spec_for_posting.extra = {**spec.extra, "dry_run": dry_run}
        task = AgentTask(
            run_id=run_id,
            run_dir=str(run_dir),
            spec=spec_for_posting,
            inputs={"qc": run_meta.get("stages", {}).get("qc", {}).get("outputs", {})},
            user_id=run_owner,
        )

        try:
            result = posting_agent.run(task)
        except Exception as e:
            err_msg = f"Posting agent crashed: {e}"
            if dry_run:
                run_meta = load_run(run_dir)
                run_meta["status"] = "APPROVED"
                save_run(run_dir, run_meta)
                append_event(run_dir, "dry_run", {"status": "failed", "error": err_msg})
            else:
                update_stage_status(run_dir, "posting", "failed", error=err_msg)
                _mark_run_failed(run_dir, err_msg)
                clear_worker(run_dir)
            return AgentResult(status="failed", error=err_msg)

        if dry_run:
            run_meta = load_run(run_dir)
            run_meta["status"] = "APPROVED"
            run_meta["last_dry_run_at"] = datetime.now(timezone.utc).isoformat()
            save_run(run_dir, run_meta)
            append_event(
                run_dir,
                "dry_run",
                {"status": result.status, "summary": result.summary, "error": result.error},
            )
            return result

        try:
            # Evaluate per-platform outcomes from posting/result.json
            result_file = run_dir / "posting" / "result.json"
            posts: List[Dict[str, Any]] = []
            if result_file.exists():
                with open(result_file, "r", encoding="utf-8") as f:
                    posts = json.load(f).get("posts", []) or []

            norm_statuses = [
                "published" if p.get("status") == "ok" else str(p.get("status", "")).lower()
                for p in posts
            ]
            unknown_count = sum(1 for s in norm_statuses if s == "unknown")
            published_count = sum(1 for s in norm_statuses if s == "published")
            failed_count = sum(1 for s in norm_statuses if s == "failed")
            skipped_count = sum(1 for s in norm_statuses if s == "skipped")

            if unknown_count > 0:
                err_msg = "Publish outcome uncertain — check Instagram first before retrying."
                update_stage_status(
                    run_dir,
                    "posting",
                    "unknown",
                    summary=result.summary,
                    error=err_msg,
                    outputs=result.outputs,
                )
                run_meta = load_run(run_dir)
                run_meta["status"] = "PUBLISH_UNCERTAIN"
                run_meta["error"] = err_msg
                save_run(run_dir, run_meta)
                append_event(
                    run_dir,
                    "publish_uncertain",
                    {"error": err_msg, "unknown_count": unknown_count, "posts": posts},
                )
                return AgentResult(
                    status="failed",
                    outputs=result.outputs,
                    error="PUBLISH_UNCERTAIN: Check Instagram first before retrying.",
                )

            if result.status == "ok" and published_count >= 1 and failed_count == 0:
                update_stage_status(
                    run_dir,
                    "posting",
                    "ok",
                    summary=result.summary,
                    error="",
                    outputs=result.outputs,
                )
                run_meta = load_run(run_dir)
                run_meta["status"] = "COMPLETED"
                run_meta.pop("error", None)
                save_run(run_dir, run_meta)
                append_event(run_dir, "published", {"summary": result.summary, "published_count": published_count})
            elif result.status == "ok" and posts and published_count == 0 and failed_count == 0 and skipped_count == len(posts):
                msg = "All target platforms were skipped; nothing was published. Run remains APPROVED."
                update_stage_status(
                    run_dir,
                    "posting",
                    "skipped",
                    summary=msg,
                    error="",
                    outputs=result.outputs,
                )
                run_meta = load_run(run_dir)
                run_meta["status"] = "APPROVED"
                run_meta["error"] = msg
                save_run(run_dir, run_meta)
                append_event(run_dir, "publish_all_skipped", {"message": msg})
                return AgentResult(status="skipped", outputs=result.outputs, summary=msg)
            else:
                err_msg = result.error or (
                    f"Publish did not complete cleanly (published={published_count}, failed={failed_count}, skipped={skipped_count})."
                )
                update_stage_status(
                    run_dir,
                    "posting",
                    "failed",
                    summary=result.summary,
                    error=err_msg,
                    outputs=result.outputs,
                )
                _mark_run_failed(run_dir, err_msg)
        finally:
            clear_worker(run_dir)

        return result


def resolve_publish_uncertain(
    run_id: str,
    *,
    is_published: bool,
    permalink: str = "",
    confirmed_not_live: bool = False,
    reviewer: str = "human",
    base_dir: Optional[Union[str, Path]] = None,
    user_id: str = "local",
) -> Dict[str, Any]:
    """Explicitly resolve a PUBLISH_UNCERTAIN or dead-worker PUBLISHING run."""
    run_dir = get_run_dir(run_id, base_dir=base_dir)
    if not (run_dir / "run.json").exists():
        raise FileNotFoundError(f"Run metadata not found at {run_dir / 'run.json'}")

    assert_run_owner(load_run(run_dir), user_id)

    with RunLock(run_dir, operation="resolve_publish_uncertain"):
        run_meta = load_run(run_dir)
        assert_run_owner(run_meta, user_id)
        status = run_meta.get("status")
        worker_pid = run_meta.get("worker_pid")

        is_stuck_dead_publishing = status == "PUBLISHING" and (
            worker_pid is None or not is_pid_alive(worker_pid)
        )
        if status != "PUBLISH_UNCERTAIN" and not is_stuck_dead_publishing:
            if status == "PUBLISHING":
                raise RuntimeError(
                    f"Cannot resolve run '{run_id}': status is 'PUBLISHING' and worker PID {worker_pid} is still alive."
                )
            raise RuntimeError(
                f"Cannot resolve run '{run_id}': status is '{status}', expected 'PUBLISH_UNCERTAIN' "
                "or 'PUBLISHING' with a dead/missing worker PID."
            )

        now_utc = datetime.now(timezone.utc).isoformat()
        if is_published:
            clean_permalink = (permalink or "").strip()
            if not clean_permalink:
                raise ValueError(
                    "A non-empty permalink is required when resolving an uncertain publish as published."
                )

            result_file = run_dir / "posting" / "result.json"
            if result_file.exists():
                with open(result_file, "r", encoding="utf-8") as f:
                    result_data = json.load(f)
                if not isinstance(result_data, dict):
                    result_data = {"posts": []}
            else:
                result_data = {"posts": []}

            posts = result_data.setdefault("posts", [])
            updated = False
            for post in posts:
                if str(post.get("status", "")).lower() == "unknown":
                    post["status"] = "published"
                    post["permalink"] = clean_permalink
                    post["resolved_by"] = reviewer
                    post["resolved_at"] = now_utc
                    updated = True
            if not updated:
                for post in posts:
                    if str(post.get("platform", "")).lower() == "instagram":
                        post["status"] = "published"
                        post["permalink"] = clean_permalink
                        post["resolved_by"] = reviewer
                        post["resolved_at"] = now_utc
                        updated = True
                        break
            if not updated:
                target_platforms = run_meta.get("spec", {}).get("platforms") or ["instagram"]
                if posts:
                    posts[0]["status"] = "published"
                    posts[0]["permalink"] = clean_permalink
                    posts[0]["resolved_by"] = reviewer
                    posts[0]["resolved_at"] = now_utc
                else:
                    posts.append(
                        {
                            "platform": target_platforms[0],
                            "status": "published",
                            "platform_post_id": None,
                            "permalink": clean_permalink,
                            "resolved_by": reviewer,
                            "resolved_at": now_utc,
                        }
                    )

            _write_json_atomic(result_file, result_data)
            update_stage_status(
                run_dir,
                "posting",
                "ok",
                summary=f"Resolved as published ({clean_permalink})",
                error="",
                outputs={"result": str(result_file)},
            )
            run_meta = load_run(run_dir)
            run_meta["status"] = "COMPLETED"
            run_meta["worker_pid"] = None
            run_meta.pop("error", None)
            run_meta.pop("interrupted_reason", None)
            save_run(run_dir, run_meta)
            append_event(
                run_dir,
                "publish_uncertain_resolved_published",
                {
                    "permalink": clean_permalink,
                    "reviewer": reviewer,
                    "previous_status": status,
                },
            )
            return run_meta

        if not confirmed_not_live:
            raise ValueError(
                "confirmed_not_live=True is required to confirm the post is not live on Instagram "
                "and return the run to APPROVED."
            )

        result_file = run_dir / "posting" / "result.json"
        if result_file.exists():
            with open(result_file, "r", encoding="utf-8") as f:
                result_data = json.load(f)
            if isinstance(result_data, dict):
                posts = result_data.get("posts", [])
                changed = False
                note = f"Confirmed not live on Instagram by {reviewer} at {now_utc}"
                for post in posts:
                    if isinstance(post, dict) and str(post.get("status", "")).lower() == "unknown":
                        post["status"] = "failed"
                        prev_err = str(post.get("error") or "").strip()
                        post["error"] = f"{note} (previous error: {prev_err})" if prev_err else note
                        post["resolved_by"] = reviewer
                        post["resolved_at"] = now_utc
                        post["resolution"] = "not_live"
                        changed = True
                if changed:
                    _write_json_atomic(result_file, result_data)

        update_stage_status(
            run_dir,
            "posting",
            "pending",
            summary="Confirmed not live; returned to APPROVED for retry",
            error="",
        )
        run_meta = load_run(run_dir)
        run_meta["status"] = "APPROVED"
        run_meta["worker_pid"] = None
        run_meta.pop("error", None)
        run_meta.pop("interrupted_reason", None)
        save_run(run_dir, run_meta)
        append_event(
            run_dir,
            "publish_uncertain_resolved_not_live",
            {
                "confirmed_not_live": True,
                "reviewer": reviewer,
                "previous_status": status,
                "resolved_at": now_utc,
            },
        )
        return run_meta


def get_status(
    run_id: str,
    base_dir: Optional[Union[str, Path]] = None,
    user_id: str = "local",
) -> Dict[str, Any]:
    """Retrieve run status summary, marking dead RUNNING workers as INTERRUPTED."""
    run_dir = get_run_dir(run_id, base_dir=base_dir)
    run_meta = load_run(run_dir)
    assert_run_owner(run_meta, user_id)
    return detect_interrupted(run_meta)


def main() -> int:
    """CLI dispatcher: new|execute|resume|approve|reject|publish|status|list."""
    load_project_env()
    runs_dir = get_default_runs_dir()

    parser = argparse.ArgumentParser(description="Multi-Agent Pipeline CLI")
    subparsers = parser.add_subparsers(dest="subcommand", required=True)

    # new
    new_parser = subparsers.add_parser("new", help="Create (and optionally execute) a new run")
    new_parser.add_argument("--mode", default="generate", choices=["generate", "script", "character", "video"])
    new_parser.add_argument("--topic", default=None)
    new_parser.add_argument("--script", default=None)
    new_parser.add_argument("--character-text", default=None)
    new_parser.add_argument("--character-image", default=None)
    new_parser.add_argument("--video", default=None, dest="video_path")
    new_parser.add_argument("--video-engine", default=None, dest="video_engine")
    new_parser.add_argument("--platforms", nargs="+", default=["instagram"])
    new_parser.add_argument("--create-only", action="store_true", help="Create run folder without executing")
    new_parser.add_argument("--user-id", default="local", dest="user_id")

    # execute
    exec_parser = subparsers.add_parser("execute", help="Execute a created run")
    exec_parser.add_argument("run_id")
    exec_parser.add_argument("--user-id", default="local", dest="user_id")

    # resume
    resume_parser = subparsers.add_parser("resume", help="Resume a failed or interrupted run")
    resume_parser.add_argument("run_id")
    resume_parser.add_argument("--user-id", default="local", dest="user_id")

    # approve
    approve_parser = subparsers.add_parser("approve", help="Approve a run in PENDING_APPROVAL")
    approve_parser.add_argument("run_id")
    approve_parser.add_argument("--reviewer", default="human")
    approve_parser.add_argument("--notes", default="")
    approve_parser.add_argument("--user-id", default="local", dest="user_id")

    # reject
    reject_parser = subparsers.add_parser("reject", help="Reject a run (prevents publishing)")
    reject_parser.add_argument("run_id")
    reject_parser.add_argument("--reason", required=True)
    reject_parser.add_argument("--reviewer", default="human")
    reject_parser.add_argument("--user-id", default="local", dest="user_id")

    # publish
    publish_parser = subparsers.add_parser("publish", help="Publish an approved run")
    publish_parser.add_argument("run_id")
    publish_parser.add_argument("--dry-run", action="store_true")
    publish_parser.add_argument(
        "--confirm-retry-publishing",
        action="store_true",
        help="Explicitly retry a run stuck in PUBLISHING after checking Instagram",
    )
    publish_parser.add_argument("--user-id", default="local", dest="user_id")

    # status
    status_parser = subparsers.add_parser("status", help="Get status of a run")
    status_parser.add_argument("run_id")
    status_parser.add_argument("--user-id", default="local", dest="user_id")

    # list
    list_parser = subparsers.add_parser("list", help="List all runs")
    list_parser.add_argument("--user-id", default="local", dest="user_id")

    args = parser.parse_args()
    cli_user_id = (args.user_id or "").strip() or "local"

    if args.subcommand == "new":
        spec = RunSpec(
            mode=args.mode,
            topic=args.topic,
            script=args.script,
            character_text=args.character_text,
            character_image=args.character_image,
            video_path=args.video_path,
            video_engine=args.video_engine,
            platforms=args.platforms,
            user_id=cli_user_id,
        )
        run_id = create_run(spec, base_dir=runs_dir, user_id=cli_user_id)
        if not args.create_only:
            execute_run(run_id, base_dir=runs_dir, user_id=cli_user_id)
        status_info = get_status(run_id, base_dir=runs_dir, user_id=cli_user_id)
        print(f"Run created: {run_id}")
        print(f"Current Status: {status_info.get('status')}")
        return 0

    elif args.subcommand == "execute":
        execute_run(args.run_id, base_dir=runs_dir, user_id=cli_user_id)
        status_info = get_status(args.run_id, base_dir=runs_dir, user_id=cli_user_id)
        print(f"Run executed: {args.run_id}")
        print(f"Current Status: {status_info.get('status')}")
        return 0 if status_info.get("status") == "PENDING_APPROVAL" else 1

    elif args.subcommand == "resume":
        resume_run(args.run_id, base_dir=runs_dir, user_id=cli_user_id)
        status_info = get_status(args.run_id, base_dir=runs_dir, user_id=cli_user_id)
        print(f"Run resumed: {args.run_id}")
        print(f"Current Status: {status_info.get('status')}")
        return 0 if status_info.get("status") == "PENDING_APPROVAL" else 1

    elif args.subcommand == "approve":
        app_data = approve(
            args.run_id,
            reviewer=args.reviewer,
            notes=args.notes,
            base_dir=runs_dir,
            user_id=cli_user_id,
        )
        print(f"Run {args.run_id} approved: {json.dumps(app_data)}")
        return 0

    elif args.subcommand == "reject":
        rej_data = reject(
            args.run_id,
            reason=args.reason,
            reviewer=args.reviewer,
            base_dir=runs_dir,
            user_id=cli_user_id,
        )
        print(f"Run {args.run_id} rejected: {json.dumps(rej_data)}")
        return 0

    elif args.subcommand == "publish":
        res = publish(
            args.run_id,
            dry_run=args.dry_run,
            confirm_retry_publishing=args.confirm_retry_publishing,
            base_dir=runs_dir,
            user_id=cli_user_id,
        )
        print(f"Publish result for {args.run_id}: status={res.status} summary={res.summary}")
        return 0 if res.status in ("ok", "skipped") else 1

    elif args.subcommand == "status":
        info = get_status(args.run_id, base_dir=runs_dir, user_id=cli_user_id)
        print(json.dumps(info, indent=2))
        return 0

    elif args.subcommand == "list":
        runs = list_runs(base_dir=runs_dir, user_id=cli_user_id)
        for r in runs:
            print(f"{r.get('run_id')}\t{r.get('status')}\t{r.get('created_at')}\t{r.get('spec', {}).get('topic') or ''}")
        return 0

    return 0


if __name__ == "__main__":
    sys.exit(main())
