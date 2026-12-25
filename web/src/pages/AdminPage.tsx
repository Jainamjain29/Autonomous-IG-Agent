import { useEffect, useState } from 'react';
import { ErrorBanner, LoadingState } from '../components/StateBlocks';
import { FunctionApiError, getAdminOverview } from '../lib/functionsClient';

type AdminData = Awaited<ReturnType<typeof getAdminOverview>>;

function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

export function AdminPage({ mode = 'admin' }: { mode?: 'admin' | 'setup' }) {
  const [data, setData] = useState<AdminData | null>(null);
  const [notFound, setNotFound] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let active = true;
    getAdminOverview()
      .then((res) => {
        if (active) setData(res);
      })
      .catch((err) => {
        if (!active) return;
        if (err instanceof FunctionApiError && err.status === 404) {
          setNotFound(true);
        } else {
          setError(err instanceof Error ? err.message : 'Could not load overview.');
        }
      });
    return () => {
      active = false;
    };
  }, []);

  if (notFound) {
    return (
      <div className="stack-lg">
        <h1>404 — Not found</h1>
        <p className="page-desc">This page does not exist.</p>
      </div>
    );
  }

  if (error) return <ErrorBanner message={error} />;
  if (!data) return <LoadingState label="Loading…" />;

  return (
    <div className="stack-lg">
      <div className="page-header">
        <div>
          <h1>{mode === 'setup' ? 'Owner Setup' : 'Admin'}</h1>
          <p className="page-desc">
            {mode === 'setup'
              ? 'Missing secret names and exact OAuth redirect URLs for Meta and Google.'
              : 'Aggregate counts only — no user scripts, topics, or tokens.'}
          </p>
        </div>
      </div>

      <section className="card stack" aria-label="Missing secrets">
        <h2>Missing secrets (names only)</h2>
        {data.missing_secrets.length === 0 ? (
          <p className="field-hint">All optional and required Netlify secret names are set.</p>
        ) : (
          <ul style={{ paddingLeft: '1.25rem' }}>
            {data.missing_secrets.map((name) => (
              <li key={name}><code>{name}</code></li>
            ))}
          </ul>
        )}
      </section>

      <section className="card stack" aria-label="OAuth redirect URLs">
        <h2>OAuth redirect URLs</h2>
        <div className="field">
          <div className="field-label">Meta (Instagram Login)</div>
          <code style={{ wordBreak: 'break-all' }}>{data.callbacks.instagram}</code>
        </div>
        <div className="field">
          <div className="field-label">Google (YouTube OAuth)</div>
          <code style={{ wordBreak: 'break-all' }}>{data.callbacks.youtube}</code>
        </div>
      </section>

      {mode === 'admin' && (
        <>
          <section className="card stack" aria-label="System stats">
            <h2>Overview</h2>
            <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(140px, 1fr))', gap: '0.75rem' }}>
              <div>
                <div className="field-label">Users</div>
                <strong>{data.user_count}</strong>
              </div>
              <div>
                <div className="field-label">Total storage</div>
                <strong>{formatBytes(data.total_storage_bytes)} / 900 MB pause</strong>
              </div>
            </div>
            <div className="stack">
              <h3>Jobs by status</h3>
              {Object.keys(data.jobs_by_status).length === 0 ? (
                <p className="field-hint">No jobs yet.</p>
              ) : (
                Object.entries(data.jobs_by_status).map(([st, cnt]) => (
                  <div key={st} className="account-row">
                    <span>{st}</span>
                    <strong>{cnt}</strong>
                  </div>
                ))
              )}
            </div>
          </section>

          <section className="card stack" aria-label="Recent failures">
            <h2>Recent failures</h2>
            {data.recent_failures.length === 0 ? (
              <p className="field-hint">No failed or interrupted jobs.</p>
            ) : (
              data.recent_failures.map((f) => (
                <div key={f.id} className="account-row" style={{ flexWrap: 'wrap' }}>
                  <span><code>{f.id.slice(0, 8)}</code> · {f.type} · {f.status}</span>
                  <span className="field-hint">{new Date(f.created_at).toLocaleString()}</span>
                </div>
              ))
            )}
          </section>
        </>
      )}
    </div>
  );
}
