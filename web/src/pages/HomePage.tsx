import { useCallback, useEffect, useMemo, useState } from 'react';
import { Link } from 'react-router-dom';
import { listRuns } from '../lib/api';
import { useAuth } from '../lib/auth';
import { formatDataError } from '../lib/authErrors';
import { PLATFORM_OPTIONS, VIDEO_ENGINE_OPTIONS } from '../lib/providers';
import type { RunRecord } from '../lib/types';
import { IconPlus } from '../components/Icons';
import { EmptyState, ErrorBanner, LoadingState, StatusBadge } from '../components/StateBlocks';

function getRunTitle(run: RunRecord): string {
  if (run.topic.trim()) return run.topic.trim();
  if (run.mode === 'script' && run.script.trim()) {
    const first = run.script.trim().split('\n')[0];
    return first.length > 64 ? `${first.slice(0, 64)}…` : first;
  }
  if (run.mode === 'character' && run.character_description.trim()) {
    const first = run.character_description.trim().split('\n')[0];
    return first.length > 64 ? `${first.slice(0, 64)}…` : first;
  }
  return 'Untitled draft';
}

function formatDate(iso: string): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return '';
  return date.toLocaleDateString(undefined, {
    month: 'short',
    day: 'numeric',
    year: 'numeric',
  });
}

function formatPlatforms(platforms: string[]): string {
  return platforms
    .map((p) => PLATFORM_OPTIONS.find((opt) => opt.value === p)?.label ?? p)
    .join(', ');
}

function formatEngine(engine: string): string {
  return VIDEO_ENGINE_OPTIONS.find((opt) => opt.value === engine)?.label ?? engine;
}

export function HomePage() {
  const { user } = useAuth();
  const [runs, setRuns] = useState<RunRecord[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');

  const load = useCallback(async () => {
    if (!user) return;
    setLoading(true);
    setError('');
    try {
      const data = await listRuns(user.id);
      setRuns(data);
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
    return Array.from(map.entries());
  }, [runs]);

  return (
    <div className="stack-lg">
      <div className="page-header">
        <div className="page-header-row">
          <div>
            <h1>My Reels</h1>
            <p className="page-desc">Your saved drafts and Reels grouped by status.</p>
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
          description="Create your first draft with a topic, script, or character description."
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
              {items.map((run) => (
                <Link key={run.id} to={`/reels/${run.id}`} className="run-card">
                  <div className="run-card-top">
                    <span className="run-card-title">{getRunTitle(run)}</span>
                    <StatusBadge status={run.status} />
                  </div>
                  <div className="run-card-meta">
                    <span>{run.mode}</span>
                    <span>{formatPlatforms(run.platforms)}</span>
                    <span>{formatEngine(run.video_engine)}</span>
                    {formatDate(run.created_at) && <span>{formatDate(run.created_at)}</span>}
                  </div>
                </Link>
              ))}
            </section>
          ))}
        </div>
      )}
    </div>
  );
}
