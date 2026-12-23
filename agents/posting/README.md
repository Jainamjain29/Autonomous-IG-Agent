# Posting Agent

The Posting Agent takes an approved video and publishes it across target social media platforms (e.g. Instagram Reels, YouTube Shorts).

## Contract Specification

### Inputs
- Only executed after `approval.json` exists and QC passed.
- Reads `content/plan.json` for captions and hashtags.
- Reads `sync_merge/output.json` for final video path (or `task.spec.video_path`).
- `task.spec.platforms`: List of target platforms (default: `["instagram"]`).

### Primary Output File
`posting/result.json` written inside the run folder (`task.run_dir/posting/result.json`).

### Exact Output JSON Fields
```json
{
  "posts": [
    {
      "platform": "instagram",
      "status": "published",
      "platform_post_id": "17901234567890123",
      "permalink": "https://www.instagram.com/reel/Cxxxxxx/",
      "error": null
    }
  ]
}
```

#### Allowed Status Values (Written to result.json)
- `published`: Post was successfully published to the platform.
- `failed`: Publish attempt failed for this platform (definite failure before or at publish).
- `skipped`: Platform was skipped (e.g. not configured, such as missing credentials).
- `dry_run`: Dry run validation succeeded; no network call or publishing performed.
- `unknown`: Publish outcome is uncertain (e.g. timeout, connection drop, 5xx, or missing id during `media_publish`). Automatic re-publish is refused with `PUBLISH_UNCERTAIN: Check Instagram first` until verified manually.

*Read compatibility*: When reading an existing `posting/result.json`, legacy status `ok` is treated as `published` (skipped as already published, never double-posted) and normalized to `published` in any updated output.

## Pipeline Safety Gates
- `core.pipeline.publish(run_id, dry_run=..., confirm_retry_publishing=...)` enforces:
  - Refuses `REJECTED`, `COMPLETED`, and unconfirmed stuck `PUBLISHING` runs (requiring explicit confirmation after checking Instagram).
  - Verifies SHA-256 digests of `content/plan.json` and the final video against `approval.json`.
  - Dry runs return the run to `APPROVED` and log a `dry_run` event.
  - `COMPLETED` is set only when ≥1 platform is `"published"` and 0 failed; all-skipped runs return to `APPROVED`.
- In `dashboard/app.py`, publishing requires a two-step confirmation naming the target account and platforms, and is disabled while a publish is running.
