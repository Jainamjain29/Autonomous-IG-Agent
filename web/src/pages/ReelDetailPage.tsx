import { useCallback, useEffect, useState } from 'react';
import { Link, useNavigate, useParams } from 'react-router-dom';
import { deleteDraftRun, getRun, updateDraftRun } from '../lib/api';
import { useAuth } from '../lib/auth';
import { formatDataError } from '../lib/authErrors';
import { PLATFORM_OPTIONS, VIDEO_ENGINE_OPTIONS, VOICE_OPTIONS } from '../lib/providers';
import type { DraftRunInput, RunRecord } from '../lib/types';
import { IconArrowLeft } from '../components/Icons';
import { ReelForm } from '../components/ReelForm';
import {
  EmptyState,
  ErrorBanner,
  InfoBanner,
  LoadingState,
  StatusBadge,
  SuccessBanner,
} from '../components/StateBlocks';

export function ReelDetailPage() {
  const { id } = useParams<{ id: string }>();
  const { user } = useAuth();
  const navigate = useNavigate();

  const [run, setRun] = useState<RunRecord | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [editing, setEditing] = useState(false);
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [notice, setNotice] = useState('');

  const load = useCallback(async () => {
    if (!user || !id) {
      setLoading(false);
      return;
    }
    setLoading(true);
    setError('');
    try {
      const record = await getRun(id, user.id);
      setRun(record);
    } catch (err) {
      setError(formatDataError(err));
    } finally {
      setLoading(false);
    }
  }, [id, user]);

  useEffect(() => {
    void load();
  }, [load]);

  const handleUpdate = async (input: DraftRunInput) => {
    if (!user || !run) return;
    try {
      const updated = await updateDraftRun(run.id, user.id, input);
      setRun(updated);
      setEditing(false);
      setNotice('Draft updated.');
    } catch (err) {
      throw new Error(formatDataError(err));
    }
  };

  const handleDelete = async () => {
    if (!user || !run) return;
    setDeleting(true);
    setError('');
    try {
      await deleteDraftRun(run.id, user.id);
      navigate('/', { replace: true });
    } catch (err) {
      setError(formatDataError(err));
      setDeleting(false);
    }
  };

  const isDraft = (run?.status ?? '').toUpperCase() === 'DRAFT';

  const platformLabel = (platforms: string[]) =>
    platforms
      .map((p) => PLATFORM_OPTIONS.find((opt) => opt.value === p)?.label ?? p)
      .join(', ');

  const engineLabel = (engine: string) =>
    VIDEO_ENGINE_OPTIONS.find((opt) => opt.value === engine)?.label ?? engine;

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
          <h1>Reel details</h1>
          {run && <StatusBadge status={run.status} />}
        </div>
      </div>

      {loading && <LoadingState label="Loading Reel details…" />}

      {!loading && error && (
        <div className="stack">
          <ErrorBanner message={error} />
          <button type="button" className="btn btn-secondary" onClick={() => void load()}>
            Try again
          </button>
        </div>
      )}

      {!loading && !error && !run && (
        <EmptyState
          title="Reel not found"
          description="This draft may have been deleted or belongs to another account."
          action={
            <Link to="/" className="btn btn-primary">
              Back to Home
            </Link>
          }
        />
      )}

      {!loading && !error && run && editing && isDraft && (
        <div className="card">
          <ReelForm
            initial={run}
            submitLabel="Save changes"
            submittingLabel="Saving…"
            onSubmit={handleUpdate}
            onCancel={() => setEditing(false)}
          />
        </div>
      )}

      {!loading && !error && run && !editing && (
        <div className="card stack">
          {notice && <SuccessBanner message={notice} />}
          {isDraft && (
            <InfoBanner message="Making Reels from the website is coming in the next update" />
          )}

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
                <dt className="detail-label">Script</dt>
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
              <dd className="detail-value">{engineLabel(run.video_engine)}</dd>
            </div>
            <div className="detail-item">
              <dt className="detail-label">Voice</dt>
              <dd className="detail-value">{voiceLabel(run.voice)}</dd>
            </div>
            <div className="detail-item">
              <dt className="detail-label">Created</dt>
              <dd className="detail-value">
                {new Date(run.created_at).toLocaleString()}
              </dd>
            </div>
          </dl>

          {isDraft && !confirmDelete && (
            <>
              <hr className="divider" />
              <div className="btn-row">
                <button
                  type="button"
                  id="edit-draft-btn"
                  className="btn btn-secondary"
                  onClick={() => {
                    setNotice('');
                    setEditing(true);
                  }}
                >
                  Edit draft
                </button>
                <button
                  type="button"
                  id="delete-draft-btn"
                  className="btn btn-danger"
                  onClick={() => setConfirmDelete(true)}
                >
                  Delete draft
                </button>
              </div>
            </>
          )}

          {isDraft && confirmDelete && (
            <div className="confirm-box" role="alertdialog" aria-label="Confirm delete draft">
              <p>Delete this draft permanently? This cannot be undone.</p>
              <div className="btn-row">
                <button
                  type="button"
                  className="btn btn-secondary"
                  onClick={() => setConfirmDelete(false)}
                  disabled={deleting}
                >
                  Keep draft
                </button>
                <button
                  type="button"
                  id="confirm-delete-draft-btn"
                  className="btn btn-danger"
                  onClick={() => void handleDelete()}
                  disabled={deleting}
                >
                  {deleting ? 'Deleting…' : 'Confirm delete'}
                </button>
              </div>
            </div>
          )}
        </div>
      )}
    </div>
  );
}
