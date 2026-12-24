import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Link, useNavigate, useParams } from 'react-router-dom';
import {
  createSignedUrl,
  createSignedUrlMap,
  deleteDraftRun,
  getLatestJobForRun,
  getRun,
  listCharacters,
  listRunCharacterIds,
  updateDraftRun,
} from '../lib/api';
import { useAuth } from '../lib/auth';
import { formatDataError } from '../lib/authErrors';
import {
  approveRun,
  cancelRun,
  rejectRun,
  resumeRun,
  saveRunEdits,
  startRun,
  triggerStaleCheck,
} from '../lib/functionsClient';
import {
  CAPTION_MAX_LEN,
  HASHTAGS_MAX,
  HASHTAGS_MIN,
  HOOK_RECOMMENDED_MAX_LEN,
  PIPELINE_STAGES,
  PLATFORM_OPTIONS,
  TITLE_MAX_LEN,
  VIDEO_ENGINE_OPTIONS,
  VOICE_OPTIONS,
} from '../lib/providers';
import { formatLocalDateTime, isHeartbeatStale } from '../lib/time';
import type {
  CharacterSnapshotItem,
  DraftRunInput,
  JobRecord,
  QcIssue,
  RunRecord,
  StageEntry,
} from '../lib/types';
import { IconArrowLeft, IconDownload } from '../components/Icons';
import { ReelForm } from '../components/ReelForm';
import {
  EmptyState,
  ErrorBanner,
  InfoBanner,
  LoadingState,
  StatusBadge,
  SuccessBanner,
  WarnBanner,
} from '../components/StateBlocks';

function parseHashtags(raw: string): string[] {
  return raw
    .split(/[\s,]+/)
    .map((t) => t.trim())
    .filter(Boolean)
    .map((t) => (t.startsWith('#') ? t : `#${t}`));
}

function getStageStatus(
  stages: Record<string, string | StageEntry> | null | undefined,
  key: string,
  runStatus: string,
): { status: string; detail?: string } {
  const raw = stages?.[key];
  if (typeof raw === 'string') {
    return { status: raw.toLowerCase() };
  }
  if (raw && typeof raw === 'object' && 'status' in raw) {
    return {
      status: String(raw.status || 'pending').toLowerCase(),
      detail: raw.detail || raw.error || undefined,
    };
  }
  const upper = runStatus.toUpperCase();
  if (upper === 'PENDING_APPROVAL' || upper === 'APPROVED') {
    return { status: 'done' };
  }
  return { status: 'pending' };
}

function formatIssueText(issue: string | QcIssue): string {
  if (typeof issue === 'string') return issue;
  return issue.message || issue.code || 'Quality check issue';
}

export function ReelDetailPage() {
  const { id } = useParams<{ id: string }>();
  const { user } = useAuth();
  const navigate = useNavigate();
  const staleCheckSentRef = useRef(false);

  const [run, setRun] = useState<RunRecord | null>(null);
  const [job, setJob] = useState<JobRecord | null>(null);
  const [attachedChars, setAttachedChars] = useState<CharacterSnapshotItem[]>([]);
  const [attachedCharIds, setAttachedCharIds] = useState<string[]>([]);
  const [charThumbMap, setCharThumbMap] = useState<Record<string, string>>({});
  const [videoUrl, setVideoUrl] = useState<string | null>(null);
  const [downloadUrl, setDownloadUrl] = useState<string | null>(null);

  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [actionError, setActionError] = useState('');
  const [notice, setNotice] = useState('');

  const [editingDraft, setEditingDraft] = useState(false);
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [busyAction, setBusyAction] = useState<string | null>(null);

  // Content edit state (post-generation)
  const [editTitle, setEditTitle] = useState('');
  const [editCaption, setEditCaption] = useState('');
  const [editHashtags, setEditHashtags] = useState('');
  const [editScript, setEditScript] = useState('');
  const [editingContent, setEditingContent] = useState(false);

  // Reject state
  const [rejectOpen, setRejectOpen] = useState(false);
  const [rejectReason, setRejectReason] = useState('');

  const syncEditFields = useCallback((record: RunRecord) => {
    setEditTitle(record.title ?? '');
    setEditCaption(record.caption ?? '');
    setEditHashtags((record.hashtags ?? []).join(' '));
    setEditScript(record.script_result ?? record.script ?? '');
  }, []);

  const loadMediaAndCharacters = useCallback(
    async (record: RunRecord, userId: string) => {
      if (record.video_path) {
        const [viewSigned, dlSigned] = await Promise.all([
          createSignedUrl('reels', record.video_path, 3600),
          createSignedUrl('reels', record.video_path, 3600, {
            download: `${(record.title || record.topic || 'reel').replace(/[^a-z0-9-_]+/gi, '_')}.mp4`,
          }),
        ]);
        setVideoUrl(viewSigned);
        setDownloadUrl(dlSigned ?? viewSigned);
      } else {
        setVideoUrl(null);
        setDownloadUrl(null);
      }

      // Character snapshot takes precedence once run has started; otherwise read live run_characters.
      const snapshot = Array.isArray(record.character_snapshot) ? record.character_snapshot : [];
      if (snapshot.length > 0) {
        setAttachedChars(snapshot);
        const paths = snapshot.flatMap((c) => (c.images ?? []).map((img) => img.storage_path));
        if (paths.length > 0) {
          const urls = await createSignedUrlMap('uploads', paths);
          setCharThumbMap(urls);
        }
      } else {
        try {
          const charIds = await listRunCharacterIds(record.id, userId);
          setAttachedCharIds(charIds);
          if (charIds.length > 0) {
            const allChars = await listCharacters(userId);
            const matched = charIds
              .map((cid) => allChars.find((c) => c.id === cid))
              .filter((c): c is NonNullable<typeof c> => Boolean(c));
            setAttachedChars(
              matched.map((c) => ({
                id: c.id,
                name: c.name,
                description: c.description,
                images: (c.images ?? []).map((img) => ({
                  id: img.id,
                  storage_path: img.storage_path,
                  label: img.label,
                  sort_order: img.sort_order,
                })),
              })),
            );
            const paths = matched.flatMap((c) => (c.images ?? []).map((img) => img.storage_path));
            if (paths.length > 0) {
              const urls = await createSignedUrlMap('uploads', paths);
              setCharThumbMap(urls);
            }
          } else {
            setAttachedChars([]);
          }
        } catch {
          // Optional enhancement
        }
      }
    },
    [],
  );

  const load = useCallback(
    async (silent = false) => {
      if (!user || !id) {
        setLoading(false);
        return;
      }
      if (!silent) {
        setLoading(true);
        setError('');
      }
      try {
        const record = await getRun(id, user.id);
        setRun(record);
        if (record) {
          if (!editingContent) {
            syncEditFields(record);
          }
          const latestJob = await getLatestJobForRun(record.id, user.id).catch(() => null);
          setJob(latestJob);

          // Trigger stale check once if a running job has a stale heartbeat.
          const upper = record.status.toUpperCase();
          if (
            (upper === 'RUNNING' || upper === 'QUEUED') &&
            latestJob?.heartbeat_at &&
            isHeartbeatStale(latestJob.heartbeat_at) &&
            !staleCheckSentRef.current
          ) {
            staleCheckSentRef.current = true;
            void triggerStaleCheck().catch(() => {
              // Non-fatal
            });
          }

          await loadMediaAndCharacters(record, user.id);
        }
      } catch (err) {
        if (!silent) {
          setError(formatDataError(err));
        }
      } finally {
        if (!silent) {
          setLoading(false);
        }
      }
    },
    [editingContent, id, loadMediaAndCharacters, syncEditFields, user],
  );

  useEffect(() => {
    void load(false);
  }, [load]);

  const statusUpper = (run?.status ?? '').toUpperCase();
  const isActiveJob = statusUpper === 'QUEUED' || statusUpper === 'RUNNING';

  useEffect(() => {
    if (!isActiveJob) return;
    const timer = window.setInterval(() => {
      void load(true);
    }, 4000);
    return () => window.clearInterval(timer);
  }, [isActiveJob, load]);

  const handleUpdateDraft = async (input: DraftRunInput) => {
    if (!user || !run) return;
    try {
      const updated = await updateDraftRun(run.id, user.id, input);
      setRun(updated);
      setEditingDraft(false);
      setNotice('Draft updated.');
      await loadMediaAndCharacters(updated, user.id);
    } catch (err) {
      throw new Error(formatDataError(err));
    }
  };

  const handleDeleteDraft = async () => {
    if (!user || !run) return;
    setBusyAction('delete');
    setActionError('');
    try {
      await deleteDraftRun(run.id, user.id);
      navigate('/', { replace: true });
    } catch (err) {
      setActionError(formatDataError(err));
      setBusyAction(null);
    }
  };

  const handleStart = async () => {
    if (!run) return;
    setBusyAction('start');
    setActionError('');
    setNotice('');
    try {
      const res = await startRun(run.id);
      setRun(res.run);
      if (res.job) setJob(res.job);
      setNotice('Reel queued! Progress updates automatically.');
    } catch (err) {
      setActionError(err instanceof Error ? err.message : 'Could not start Reel.');
    } finally {
      setBusyAction(null);
    }
  };

  const handleResume = async () => {
    if (!run) return;
    setBusyAction('resume');
    setActionError('');
    setNotice('');
    try {
      const res = await resumeRun(run.id);
      setRun(res.run);
      if (res.job) setJob(res.job);
      staleCheckSentRef.current = false;
      setNotice('Reel resumed.');
    } catch (err) {
      setActionError(err instanceof Error ? err.message : 'Could not resume Reel.');
    } finally {
      setBusyAction(null);
    }
  };

  const handleCancel = async () => {
    if (!run) return;
    setBusyAction('cancel');
    setActionError('');
    setNotice('');
    try {
      const res = await cancelRun(run.id);
      setRun(res.run);
      setNotice('Reel cancelled.');
    } catch (err) {
      setActionError(err instanceof Error ? err.message : 'Could not cancel Reel.');
    } finally {
      setBusyAction(null);
    }
  };

  const handleApprove = async () => {
    if (!run) return;
    setBusyAction('approve');
    setActionError('');
    setNotice('');
    try {
      const res = await approveRun(run.id);
      setRun(res.run);
      setNotice('Reel approved and ready for publishing once Instagram is connected.');
    } catch (err) {
      setActionError(err instanceof Error ? err.message : 'Could not approve Reel.');
    } finally {
      setBusyAction(null);
    }
  };

  const handleReject = async () => {
    if (!run) return;
    const reason = rejectReason.trim();
    if (!reason) {
      setActionError('Enter a reason before rejecting this Reel.');
      return;
    }
    setBusyAction('reject');
    setActionError('');
    setNotice('');
    try {
      const res = await rejectRun(run.id, reason);
      setRun(res.run);
      setRejectOpen(false);
      setRejectReason('');
      setNotice('Reel rejected.');
    } catch (err) {
      setActionError(err instanceof Error ? err.message : 'Could not reject Reel.');
    } finally {
      setBusyAction(null);
    }
  };

  const parsedTags = useMemo(() => parseHashtags(editHashtags), [editHashtags]);
  const hookLength = useMemo(() => {
    const firstLine = editCaption.split('\n')[0] ?? '';
    return firstLine.length;
  }, [editCaption]);

  const handleSaveContentEdits = async () => {
    if (!run) return;
    setActionError('');
    setNotice('');

    if (editTitle.length > TITLE_MAX_LEN) {
      setActionError(`Title must be ${TITLE_MAX_LEN} characters or fewer.`);
      return;
    }
    if (editCaption.length > CAPTION_MAX_LEN) {
      setActionError(`Caption must be ${CAPTION_MAX_LEN} characters or fewer.`);
      return;
    }
    if (parsedTags.length < HASHTAGS_MIN || parsedTags.length > HASHTAGS_MAX) {
      setActionError(`Include between ${HASHTAGS_MIN} and ${HASHTAGS_MAX} hashtags.`);
      return;
    }

    setBusyAction('save-edits');
    try {
      const res = await saveRunEdits({
        run_id: run.id,
        title: editTitle.trim(),
        caption: editCaption.trim(),
        hashtags: parsedTags,
        script_result: editScript.trim() || undefined,
      });
      const updatedRun: RunRecord = {
        ...res.run,
        qc_report: res.qc_report ?? res.run.qc_report,
      };
      setRun(updatedRun);
      syncEditFields(updatedRun);
      setEditingContent(false);
      setNotice(
        statusUpper === 'APPROVED'
          ? 'Edits saved and Quality Check re-run. Prior approval was cleared — please review and approve again.'
          : 'Edits saved and Quality Check re-run.',
      );
    } catch (err) {
      setActionError(err instanceof Error ? err.message : 'Could not save edits.');
    } finally {
      setBusyAction(null);
    }
  };

  const isDraft = statusUpper === 'DRAFT';
  const isPendingApproval = statusUpper === 'PENDING_APPROVAL';
  const isApproved = statusUpper === 'APPROVED';
  const isWaitingForQuota = statusUpper === 'WAITING_FOR_QUOTA';
  const canResume =
    statusUpper === 'INTERRUPTED' ||
    statusUpper === 'FAILED' ||
    statusUpper === 'WAITING_FOR_QUOTA';
  const canCancel = isActiveJob || isWaitingForQuota;
  const canEditContent =
    isPendingApproval || isApproved || statusUpper === 'REJECTED';

  const qcReport = run?.qc_report;
  const qcBlockers = Array.isArray(qcReport?.blockers) ? qcReport.blockers : [];
  const qcWarnings = Array.isArray(qcReport?.warnings) ? qcReport.warnings : [];
  const qcPassed =
    qcReport !== null && qcReport !== undefined
      ? qcReport.passed !== false && qcBlockers.length === 0
      : false;

  const platformLabel = (platforms: string[]) =>
    platforms
      .map((p) => PLATFORM_OPTIONS.find((opt) => opt.value === p)?.label ?? p)
      .join(', ');

  const engineLabel = (record: RunRecord) => {
    if (record.mode === 'video') return 'Existing video';
    return (
      VIDEO_ENGINE_OPTIONS.find((opt) => opt.value === record.video_engine)?.label ??
      record.video_engine
    );
  };

  const voiceLabel = (voice: string) =>
    VOICE_OPTIONS.find((opt) => opt.value === voice)?.label ?? voice;

  return (
    <div className="stack-lg">
      <div className="page-header">
        <Link to="/" className="back-link">
          <IconArrowLeft />
          <span>My Reels</span>
        </Link>
        <div className="page-header-row">
          <h1>{run?.title?.trim() || run?.topic?.trim() || 'Reel details'}</h1>
          {run && <StatusBadge status={run.status} />}
        </div>
      </div>

      {loading && <LoadingState label="Loading Reel details…" />}

      {!loading && error && (
        <div className="stack">
          <ErrorBanner message={error} />
          <button type="button" className="btn btn-secondary" onClick={() => void load(false)}>
            Try again
          </button>
        </div>
      )}

      {!loading && !error && !run && (
        <EmptyState
          title="Reel not found"
          description="This Reel may have been deleted or belongs to another account."
          action={
            <Link to="/" className="btn btn-primary">
              Back to Home
            </Link>
          }
        />
      )}

      {!loading && !error && run && editingDraft && isDraft && user && (
        <div className="card">
          <ReelForm
            userId={user.id}
            initial={run}
            initialCharacterIds={attachedCharIds}
            submitLabel="Save changes"
            submittingLabel="Saving…"
            onSubmit={handleUpdateDraft}
            onCancel={() => setEditingDraft(false)}
          />
        </div>
      )}

      {!loading && !error && run && !editingDraft && (
        <div className="stack">
          {notice && <SuccessBanner message={notice} />}
          {actionError && <ErrorBanner message={actionError} />}

          {run.error_message && (statusUpper === 'FAILED' || statusUpper === 'INTERRUPTED') && (
            <ErrorBanner message={run.error_message} />
          )}

          {run.rejected_reason && statusUpper === 'REJECTED' && (
            <WarnBanner message={`Rejected: ${run.rejected_reason}`} />
          )}

          {isWaitingForQuota && (
            <WarnBanner
              message={
                <div>
                  <strong>Paused: AI provider quota reached.</strong>{' '}
                  {run.quota_reset_at ? (
                    <span>
                      Expected reset:{' '}
                      <strong>{formatLocalDateTime(run.quota_reset_at)}</strong> (your local time).
                    </span>
                  ) : (
                    <span>Resume once your quota resets.</span>
                  )}
                </div>
              }
            />
          )}

          {isActiveJob && (
            <InfoBanner
              message={
                job?.heartbeat_at
                  ? `Working on your Reel… Last update ${formatLocalDateTime(job.heartbeat_at)}.`
                  : 'Your Reel is in the queue. This page updates automatically.'
              }
            />
          )}

          {/* Pipeline stage progress */}
          {!isDraft && (
            <section className="card stack" aria-label="Progress">
              <h2>Progress</h2>
              <ol className="stage-list">
                {PIPELINE_STAGES.map((stage) => {
                  const st = getStageStatus(run.stages, stage.key, run.status);
                  const badgeTone =
                    st.status === 'done' || st.status === 'completed' || st.status === 'succeeded'
                      ? 'status-ok'
                      : st.status === 'running' || st.status === 'in_progress'
                        ? 'status-warn'
                        : st.status === 'failed' || st.status === 'error'
                          ? 'status-danger'
                          : 'status-draft';
                  return (
                    <li key={stage.key} className="stage-row">
                      <div className="stage-row-text">
                        <strong>{stage.label}</strong>
                        <span className="field-hint">{st.detail || stage.description}</span>
                      </div>
                      <span className={`status-badge ${badgeTone}`}>
                        {st.status.replace(/_/g, ' ')}
                      </span>
                    </li>
                  );
                })}
              </ol>
            </section>
          )}

          {/* Video player & download */}
          {videoUrl && (
            <section className="card stack" aria-label="Video preview">
              <h2>Video Preview</h2>
              <div className="video-player-frame">
                <video
                  src={videoUrl}
                  controls
                  playsInline
                  preload="metadata"
                  className="video-player"
                >
                  Your browser does not support video playback.
                </video>
              </div>
              {downloadUrl && (
                <a
                  href={downloadUrl}
                  download
                  className="btn btn-secondary"
                  id="download-video-btn"
                >
                  <IconDownload />
                  <span>Download video</span>
                </a>
              )}
            </section>
          )}

          {/* Quality Check report */}
          {qcReport && (
            <section className="card stack" aria-label="Quality Check">
              <div className="page-header-row">
                <h2>Quality Check</h2>
                <span className={`status-badge ${qcPassed ? 'status-ok' : 'status-danger'}`}>
                  {qcPassed ? 'Passed' : 'Needs fixes'}
                </span>
              </div>

              {qcBlockers.length > 0 && (
                <div className="qc-group">
                  <h3 className="qc-heading qc-blocker">Blockers ({qcBlockers.length})</h3>
                  <ul className="qc-list">
                    {qcBlockers.map((issue, i) => (
                      <li key={i}>{formatIssueText(issue)}</li>
                    ))}
                  </ul>
                </div>
              )}

              {qcWarnings.length > 0 && (
                <div className="qc-group">
                  <h3 className="qc-heading qc-warning">Warnings ({qcWarnings.length})</h3>
                  <ul className="qc-list">
                    {qcWarnings.map((issue, i) => (
                      <li key={i}>{formatIssueText(issue)}</li>
                    ))}
                  </ul>
                </div>
              )}

              {qcBlockers.length === 0 && qcWarnings.length === 0 && (
                <p className="field-hint">All quality checks passed with no issues.</p>
              )}
            </section>
          )}

          {/* Post copy: Title, Script, Caption, Hashtags */}
          {(canEditContent || run.title || run.caption || run.hashtags?.length || run.script_result) && (
            <section className="card stack" aria-label="Post details">
              <div className="page-header-row">
                <h2>Script &amp; Caption</h2>
                {canEditContent && !editingContent && (
                  <button
                    type="button"
                    className="btn btn-secondary btn-sm"
                    id="edit-content-btn"
                    onClick={() => {
                      syncEditFields(run);
                      setEditingContent(true);
                    }}
                  >
                    Edit text
                  </button>
                )}
              </div>

              {editingContent ? (
                <div className="form form-compact">
                  {isApproved && (
                    <WarnBanner message="Saving edits will re-run Quality Check and clear your previous approval." />
                  )}

                  <div className="field">
                    <div className="field-label-row">
                      <label className="field-label" htmlFor="edit-title">
                        Title
                      </label>
                      <span className={`char-counter${editTitle.length > TITLE_MAX_LEN ? ' over' : ''}`}>
                        {editTitle.length}/{TITLE_MAX_LEN}
                      </span>
                    </div>
                    <input
                      id="edit-title"
                      className="input"
                      type="text"
                      value={editTitle}
                      onChange={(e) => setEditTitle(e.target.value)}
                    />
                  </div>

                  <div className="field">
                    <div className="field-label-row">
                      <label className="field-label" htmlFor="edit-caption">
                        Caption (without hashtags)
                      </label>
                      <span className={`char-counter${editCaption.length > CAPTION_MAX_LEN ? ' over' : ''}`}>
                        {editCaption.length}/{CAPTION_MAX_LEN}
                      </span>
                    </div>
                    <textarea
                      id="edit-caption"
                      className="textarea"
                      rows={5}
                      value={editCaption}
                      onChange={(e) => setEditCaption(e.target.value)}
                    />
                    {hookLength > HOOK_RECOMMENDED_MAX_LEN && (
                      <span className="field-warn">
                        Hook warning: your first line is {hookLength} characters (recommended ≤ {HOOK_RECOMMENDED_MAX_LEN}).
                      </span>
                    )}
                  </div>

                  <div className="field">
                    <div className="field-label-row">
                      <label className="field-label" htmlFor="edit-hashtags">
                        Hashtags ({HASHTAGS_MIN}–{HASHTAGS_MAX})
                      </label>
                      <span
                        className={`char-counter${
                          parsedTags.length < HASHTAGS_MIN || parsedTags.length > HASHTAGS_MAX
                            ? ' over'
                            : ''
                        }`}
                      >
                        {parsedTags.length} tags
                      </span>
                    </div>
                    <input
                      id="edit-hashtags"
                      className="input"
                      type="text"
                      placeholder="#ai #reels #tech"
                      value={editHashtags}
                      onChange={(e) => setEditHashtags(e.target.value)}
                    />
                  </div>

                  <div className="field">
                    <label className="field-label" htmlFor="edit-script">
                      Script
                    </label>
                    <textarea
                      id="edit-script"
                      className="textarea"
                      rows={5}
                      value={editScript}
                      onChange={(e) => setEditScript(e.target.value)}
                    />
                  </div>

                  <div className="btn-row">
                    <button
                      type="button"
                      className="btn btn-secondary"
                      disabled={busyAction === 'save-edits'}
                      onClick={() => {
                        setEditingContent(false);
                        syncEditFields(run);
                      }}
                    >
                      Cancel
                    </button>
                    <button
                      type="button"
                      id="save-edits-btn"
                      className="btn btn-primary"
                      disabled={busyAction === 'save-edits'}
                      onClick={() => void handleSaveContentEdits()}
                    >
                      {busyAction === 'save-edits' ? 'Saving…' : 'Save & re-check'}
                    </button>
                  </div>
                </div>
              ) : (
                <dl className="detail-list">
                  {run.title && (
                    <div className="detail-item">
                      <dt className="detail-label">Title</dt>
                      <dd className="detail-value">{run.title}</dd>
                    </div>
                  )}
                  {run.caption && (
                    <div className="detail-item">
                      <dt className="detail-label">Caption</dt>
                      <dd className="detail-value">{run.caption}</dd>
                    </div>
                  )}
                  {run.hashtags && run.hashtags.length > 0 && (
                    <div className="detail-item">
                      <dt className="detail-label">Hashtags</dt>
                      <dd className="detail-value">{run.hashtags.join(' ')}</dd>
                    </div>
                  )}
                  {run.script_result && (
                    <div className="detail-item">
                      <dt className="detail-label">Script</dt>
                      <dd className="detail-value">{run.script_result}</dd>
                    </div>
                  )}
                </dl>
              )}
            </section>
          )}

          {/* Attached characters */}
          {attachedChars.length > 0 && (
            <section className="card stack" aria-label="Attached characters">
              <h2>Characters</h2>
              <div className="stack">
                {attachedChars.map((ch, idx) => (
                  <div key={ch.id || ch.character_id || idx} className="detail-char-block">
                    <h3>{ch.name}</h3>
                    {ch.description && <p className="field-hint">{ch.description}</p>}
                    {ch.images && ch.images.length > 0 && (
                      <div className="char-gallery">
                        {ch.images.map((img, i) => {
                          const url = charThumbMap[img.storage_path];
                          return (
                            <figure key={img.id || img.storage_path || i} className="char-gallery-item">
                              <div className="char-gallery-frame">
                                {url ? (
                                  <img src={url} alt={`${ch.name} — ${img.label}`} />
                                ) : (
                                  <span className="muted-small">Image</span>
                                )}
                              </div>
                              <figcaption className="char-gallery-label">{img.label}</figcaption>
                            </figure>
                          );
                        })}
                      </div>
                    )}
                  </div>
                ))}
              </div>
            </section>
          )}

          {/* Run details & storage retention dates */}
          <section className="card stack">
            <h2>Details</h2>
            <dl className="detail-list">
              <div className="detail-item">
                <dt className="detail-label">Mode</dt>
                <dd className="detail-value">{run.mode}</dd>
              </div>
              {run.topic && (
                <div className="detail-item">
                  <dt className="detail-label">Topic</dt>
                  <dd className="detail-value">{run.topic}</dd>
                </div>
              )}
              {run.script && (
                <div className="detail-item">
                  <dt className="detail-label">Input script</dt>
                  <dd className="detail-value">{run.script}</dd>
                </div>
              )}
              {run.character_description && (
                <div className="detail-item">
                  <dt className="detail-label">Character description</dt>
                  <dd className="detail-value">{run.character_description}</dd>
                </div>
              )}
              <div className="detail-item">
                <dt className="detail-label">Platforms</dt>
                <dd className="detail-value">{platformLabel(run.platforms)}</dd>
              </div>
              <div className="detail-item">
                <dt className="detail-label">Video engine</dt>
                <dd className="detail-value">{engineLabel(run)}</dd>
              </div>
              <div className="detail-item">
                <dt className="detail-label">Voice</dt>
                <dd className="detail-value">{voiceLabel(run.voice)}</dd>
              </div>
              <div className="detail-item">
                <dt className="detail-label">Created</dt>
                <dd className="detail-value">{formatLocalDateTime(run.created_at)}</dd>
              </div>
              {run.quota_reset_at && (
                <div className="detail-item">
                  <dt className="detail-label">Quota reset time</dt>
                  <dd className="detail-value">{formatLocalDateTime(run.quota_reset_at)}</dd>
                </div>
              )}
              {run.work_expires_at && (
                <div className="detail-item">
                  <dt className="detail-label">Work folder deletion (7 days)</dt>
                  <dd className="detail-value">{formatLocalDateTime(run.work_expires_at)}</dd>
                </div>
              )}
              {run.video_expires_at && (
                <div className="detail-item">
                  <dt className="detail-label">Video deletion (30 days)</dt>
                  <dd className="detail-value">{formatLocalDateTime(run.video_expires_at)}</dd>
                </div>
              )}
            </dl>
          </section>

          {/* Publish card (explicitly not wired until Instagram integration) */}
          {(isPendingApproval || isApproved) && (
            <section className="card stack" aria-label="Publish">
              <h2>Publish</h2>
              <p className="field-hint">
                Connect your Instagram account before publishing directly from StreamOvate Studio.
              </p>
              <button
                type="button"
                className="btn btn-secondary"
                disabled
                id="publish-instagram-btn"
              >
                Connect Instagram - coming next
              </button>
            </section>
          )}

          {/* Contextual action buttons */}
          <section className="card stack" aria-label="Actions">
            <div className="btn-row">
              {isDraft && (
                <button
                  type="button"
                  id="start-reel-btn"
                  className="btn btn-primary"
                  disabled={busyAction !== null}
                  onClick={() => void handleStart()}
                >
                  {busyAction === 'start' ? 'Starting…' : 'Start Reel'}
                </button>
              )}

              {isPendingApproval && (
                <button
                  type="button"
                  id="approve-reel-btn"
                  className="btn btn-primary"
                  disabled={busyAction !== null || !qcPassed}
                  onClick={() => void handleApprove()}
                >
                  {busyAction === 'approve' ? 'Approving…' : 'Approve'}
                </button>
              )}

              {isPendingApproval && !rejectOpen && (
                <button
                  type="button"
                  id="reject-reel-btn"
                  className="btn btn-danger"
                  disabled={busyAction !== null}
                  onClick={() => setRejectOpen(true)}
                >
                  Reject
                </button>
              )}

              {canResume && (
                <button
                  type="button"
                  id="resume-reel-btn"
                  className="btn btn-primary"
                  disabled={busyAction !== null}
                  onClick={() => void handleResume()}
                >
                  {busyAction === 'resume' ? 'Resuming…' : 'Resume'}
                </button>
              )}

              {canCancel && (
                <button
                  type="button"
                  id="cancel-reel-btn"
                  className="btn btn-danger"
                  disabled={busyAction !== null}
                  onClick={() => void handleCancel()}
                >
                  {busyAction === 'cancel' ? 'Cancelling…' : 'Cancel'}
                </button>
              )}

              {isDraft && !confirmDelete && (
                <>
                  <button
                    type="button"
                    id="edit-draft-btn"
                    className="btn btn-secondary"
                    disabled={busyAction !== null}
                    onClick={() => {
                      setNotice('');
                      setEditingDraft(true);
                    }}
                  >
                    Edit draft
                  </button>
                  <button
                    type="button"
                    id="delete-draft-btn"
                    className="btn btn-danger"
                    disabled={busyAction !== null}
                    onClick={() => setConfirmDelete(true)}
                  >
                    Delete draft
                  </button>
                </>
              )}
            </div>

            {isPendingApproval && !qcPassed && (
              <p className="field-hint">
                Fix Quality Check blockers before approving this Reel.
              </p>
            )}

            {rejectOpen && (
              <div className="confirm-box" role="region" aria-label="Reject Reel">
                <label className="field-label" htmlFor="reject-reason-input">
                  Reason for rejecting (required)
                </label>
                <textarea
                  id="reject-reason-input"
                  className="textarea"
                  rows={3}
                  placeholder="Explain what needs to change…"
                  value={rejectReason}
                  onChange={(e) => setRejectReason(e.target.value)}
                />
                <div className="btn-row">
                  <button
                    type="button"
                    className="btn btn-secondary"
                    disabled={busyAction === 'reject'}
                    onClick={() => {
                      setRejectOpen(false);
                      setRejectReason('');
                    }}
                  >
                    Cancel
                  </button>
                  <button
                    type="button"
                    id="confirm-reject-btn"
                    className="btn btn-danger"
                    disabled={busyAction === 'reject'}
                    onClick={() => void handleReject()}
                  >
                    {busyAction === 'reject' ? 'Rejecting…' : 'Confirm reject'}
                  </button>
                </div>
              </div>
            )}

            {isDraft && confirmDelete && (
              <div className="confirm-box" role="alertdialog" aria-label="Confirm delete draft">
                <p>Delete this draft permanently? This cannot be undone.</p>
                <div className="btn-row">
                  <button
                    type="button"
                    className="btn btn-secondary"
                    onClick={() => setConfirmDelete(false)}
                    disabled={busyAction === 'delete'}
                  >
                    Keep draft
                  </button>
                  <button
                    type="button"
                    id="confirm-delete-draft-btn"
                    className="btn btn-danger"
                    onClick={() => void handleDeleteDraft()}
                    disabled={busyAction === 'delete'}
                  >
                    {busyAction === 'delete' ? 'Deleting…' : 'Confirm delete'}
                  </button>
                </div>
              </div>
            )}
          </section>
        </div>
      )}
    </div>
  );
}
