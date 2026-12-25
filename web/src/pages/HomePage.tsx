import { useCallback, useEffect, useMemo, useState } from 'react';
import { Link } from 'react-router-dom';
import { createSignedUrlMap, listRuns } from '../lib/api';
import { useAuth } from '../lib/auth';
import { formatDataError } from '../lib/authErrors';
import { PLATFORM_OPTIONS, VIDEO_ENGINE_OPTIONS } from '../lib/providers';
import { daysUntil, formatLocalDate, isExpiringSoon } from '../lib/time';
import type { RunRecord } from '../lib/types';
import { IconPlus } from '../components/Icons';
import { EmptyState, ErrorBanner, LoadingState, StatusBadge } from '../components/StateBlocks';

const STATUS_GROUP_ORDER = [
  'RUNNING',
  'QUEUED',
  'WAITING_FOR_QUOTA',
  'PENDING_APPROVAL',
  'INTERRUPTED',
  'FAILED',
  'APPROVED',
  'DRAFT',
  'REJECTED',
  'CANCELLED',
];

function getRunTitle(run: RunRecord): string {
  if (run.title?.trim()) return run.title.trim();
  if (run.topic.trim()) return run.topic.trim();
  if (run.mode === 'script' && run.script.trim()) {
    const first = run.script.trim().split('\n')[0];
    return first.length > 64 ? `${first.slice(0, 64)}…` : first;
  }
  if (run.mode === 'character' && run.character_description.trim()) {
    const first = run.character_description.trim().split('\n')[0];
    return first.length > 64 ? `${first.slice(0, 64)}…` : first;
  }
  if (run.mode === 'video') {
    return run.input_video_path?.split('/').pop() || 'Uploaded video Reel';
  }
  return 'Untitled draft';
}

function formatPlatforms(platforms: string[]): string {
  return platforms
    .map((p) => PLATFORM_OPTIONS.find((opt) => opt.value === p)?.label ?? p)
    .join(', ');
}

function formatEngine(run: RunRecord): string {
  if (run.mode === 'video') return 'Existing video';
  return VIDEO_ENGINE_OPTIONS.find((opt) => opt.value === run.video_engine)?.label ?? run.video_engine;
}

export function HomePage() {
  const { user } = useAuth();
  const [runs, setRuns] = useState<RunRecord[]>([]);
  const [thumbMap, setThumbMap] = useState<Record<string, string>>({});
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');

  const load = useCallback(async () => {
    if (!user) return;
    setLoading(true);
    setError('');
    try {
      const data = await listRuns(user.id);
      setRuns(data);

      const thumbPaths = data
        .map((r) => r.thumbnail_path)
        .filter((p): p is string => Boolean(p));
      if (thumbPaths.length > 0) {
        const urls = await createSignedUrlMap('reels', thumbPaths);
        setThumbMap(urls);
      } else {
        setThumbMap({});
      }
    } catch (err) {
      setError(formatDataError(err));
    } finally {
      setLoading(false);
    }
  }, [user]);

  useEffect(() => {
    void load();
  }, [load]);

  const grouped = useMemo(() => {
    const map = new Map<string, RunRecord[]>();
    for (const run of runs) {
      const key = (run.status || 'DRAFT').toUpperCase();
      const existing = map.get(key) ?? [];
      existing.push(run);
      map.set(key, existing);
    }
    return Array.from(map.entries()).sort(([a], [b]) => {
      const idxA = STATUS_GROUP_ORDER.indexOf(a);
      const idxB = STATUS_GROUP_ORDER.indexOf(b);
      if (idxA === -1 && idxB === -1) return a.localeCompare(b);
      if (idxA === -1) return 1;
      if (idxB === -1) return -1;
      return idxA - idxB;
    });
  }, [runs]);

  return (
    <div className="stack-lg">
      <div className="page-header">
        <div className="page-header-row">
          <div>
            <h1>My Reels</h1>
            <p className="page-desc">Your drafts, running jobs, and finished Reels grouped by status.</p>
          </div>
          <Link to="/create" className="btn btn-primary" id="home-create-reel-btn">
            <IconPlus />
            <span>Create Reel</span>
          </Link>
        </div>
      </div>

      {loading && <LoadingState label="Loading your Reels…" />}

      {!loading && error && (
        <div className="stack">
          <ErrorBanner message={error} />
          <button type="button" className="btn btn-secondary" onClick={() => void load()}>
            Try again
          </button>
        </div>
      )}

      {!loading && !error && runs.length === 0 && (
        <EmptyState
          title="No Reels yet"
          description="Create your first Reel with a topic, script, character, or existing video."
        />
      )}

      {!loading && !error && grouped.length > 0 && (
        <div className="stack-lg">
          {grouped.map(([status, items]) => (
            <section key={status} className="status-group" aria-label={`${status} Reels`}>
              <div className="status-group-header">
                <span>{status.replace(/_/g, ' ')}</span>
                <span>{items.length}</span>
              </div>
              {items.map((run) => {
                const thumbUrl = run.thumbnail_path ? thumbMap[run.thumbnail_path] : '';
                const expiringSoon = isExpiringSoon(run.video_expires_at, 5);
                const daysLeft = daysUntil(run.video_expires_at);
                return (
                  <Link key={run.id} to={`/reels/${run.id}`} className="run-card run-card-with-thumb">
                    {thumbUrl && (
                      <div className="run-card-thumb">
                        <img src={thumbUrl} alt="" />
                      </div>
                    )}
                    <div className="run-card-body">
                      <div className="run-card-top">
                        <span className="run-card-title">{getRunTitle(run)}</span>
                        <StatusBadge status={run.status} />
                      </div>
                      <div className="run-card-meta">
                        <span>{run.mode}</span>
                        <span>{formatPlatforms(run.platforms)}</span>
                        <span>{formatEngine(run)}</span>
                        {formatLocalDate(run.created_at) && (
                          <span>{formatLocalDate(run.created_at)}</span>
                        )}
                      </div>
                      {expiringSoon && run.video_expires_at && (
                        <span className="expiry-pill">
                          {daysLeft !== null && daysLeft <= 0
                            ? 'Video scheduled for deletion'
                            : `Deletes ${formatLocalDate(run.video_expires_at)}`}
                        </span>
                      )}
                    </div>
                  </Link>
                );
              })}
            </section>
          ))}
        </div>
      )}
      {!loading && !error && (
        <section className="card stack" aria-label="First-use checklist">
          <h2>Getting started</h2>
          <ul style={{ listStyle: 'none', padding: 0, margin: 0 }} className="stack">
            <li><Link to="/settings">1. Add an AI key</Link></li>
            <li><Link to="/create">2. Create a Reel</Link></li>
            <li>3. Review &amp; approve your Reel</li>
            <li><Link to="/accounts">4. Connect Instagram or YouTube</Link></li>
            <li>5. Publish from an approved Reel</li>
          </ul>
        </section>
      )}

      <footer className="btn-row" style={{ flexWrap: 'wrap', gap: '1rem', fontSize: '0.875rem' }}>
        <Link to="/privacy">Privacy Policy</Link>
        <Link to="/terms">Terms</Link>
        <Link to="/data-deletion">Data Deletion</Link>
      </footer>
    </div>
  );
}
