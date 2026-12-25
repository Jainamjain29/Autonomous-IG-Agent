import { useCallback, useEffect, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { EmptyState, ErrorBanner, LoadingState } from '../components/StateBlocks';
import { getInsightsSuggestions } from '../lib/functionsClient';
import { supabase } from '../lib/supabase';

interface PostMetric {
  id: string;
  platform: string;
  external_post_id: string;
  permalink: string;
  posted_at: string | null;
  views: number | null;
  likes: number | null;
  comments: number | null;
  shares: number | null;
  saves: number | null;
  reach: number | null;
}

interface AccountMetric {
  metric_date: string;
  platform: string;
  followers_count: number | null;
}

interface SuggestionSet {
  summary: string;
  suggestions: Array<{ title: string; reason: string; idea_topic: string }>;
  model_used: string;
  created_at: string;
}

function fmt(n: number | null): string {
  return typeof n === 'number' ? n.toLocaleString() : '—';
}

function sumNullable(rows: PostMetric[], key: 'views' | 'likes' | 'comments' | 'shares' | 'saves' | 'reach'): string {
  const vals = rows.map((r) => r[key]).filter((v): v is number => typeof v === 'number');
  return vals.length ? vals.reduce((a, b) => a + b, 0).toLocaleString() : '—';
}

export function InsightsPage() {
  const navigate = useNavigate();
  const [posts, setPosts] = useState<PostMetric[]>([]);
  const [followers, setFollowers] = useState<AccountMetric[]>([]);
  const [suggestion, setSuggestion] = useState<SuggestionSet | null>(null);
  const [loading, setLoading] = useState(true);
  const [busyAi, setBusyAi] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const [pRes, aRes, sRes] = await Promise.all([
        supabase
          .from('post_metrics')
          .select('id,platform,external_post_id,permalink,posted_at,views,likes,comments,shares,saves,reach')
          .order('posted_at', { ascending: false }),
        supabase
          .from('account_metrics_daily')
          .select('metric_date,platform,followers_count')
          .order('metric_date', { ascending: true })
          .limit(30),
        supabase
          .from('insight_suggestions')
          .select('summary,suggestions,model_used,created_at')
          .order('created_at', { ascending: false })
          .limit(1),
      ]);
      if (pRes.error) throw pRes.error;
      setPosts((pRes.data as PostMetric[] | null) ?? []);
      setFollowers((aRes.data as AccountMetric[] | null) ?? []);
      const sRow = (sRes.data as SuggestionSet[] | null)?.[0];
      if (sRow) setSuggestion(sRow);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not load insights.');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const handleGetSuggestions = async () => {
    setBusyAi(true);
    setError(null);
    try {
      const res = await getInsightsSuggestions();
      setSuggestion(res);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not get suggestions.');
    } finally {
      setBusyAi(false);
    }
  };

  const hasEnough = posts.length >= 5;
  const bestReels = [...posts]
    .filter((p) => typeof p.views === 'number')
    .sort((a, b) => (b.views ?? 0) - (a.views ?? 0))
    .slice(0, 3);

  const byHour = new Map<number, number[]>();
  for (const p of posts) {
    if (!p.posted_at || typeof p.views !== 'number') continue;
    const h = new Date(p.posted_at).getHours();
    byHour.set(h, [...(byHour.get(h) ?? []), p.views]);
  }
  let bestTimeLabel: string | null = null;
  let bestAvg = -1;
  for (const [h, vs] of byHour.entries()) {
    const avg = vs.reduce((a, b) => a + b, 0) / vs.length;
    if (avg > bestAvg) {
      bestAvg = avg;
      const suffix = h >= 12 ? 'PM' : 'AM';
      const hr = h % 12 === 0 ? 12 : h % 12;
      bestTimeLabel = `${hr}:00 ${suffix}`;
    }
  }

  return (
    <div className="stack-lg">
      <div className="page-header" style={{ flexWrap: 'wrap', gap: '0.75rem' }}>
        <div>
          <h1>Insights</h1>
          <p className="page-desc">Daily numbers from your own connected accounts. Missing values show as —.</p>
        </div>
        {hasEnough && (
          <button
            type="button"
            id="get-suggestions-btn"
            className="btn btn-primary"
            disabled={busyAi}
            onClick={() => void handleGetSuggestions()}
          >
            {busyAi ? 'Thinking…' : 'Get suggestions'}
          </button>
        )}
      </div>

      {error && <ErrorBanner message={error} />}

      {loading ? (
        <LoadingState label="Loading insights…" />
      ) : !hasEnough ? (
        <EmptyState
          title="Not enough data yet"
          description={`Publish at least 5 Reels with collected metrics to unlock totals, best times, and AI suggestions (${posts.length}/5 so far).`}
        />
      ) : (
        <div className="stack-lg">
          <section className="card" aria-label="Totals">
            <h2>Totals</h2>
            <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(110px, 1fr))', gap: '0.75rem' }}>
              <div><div className="field-label">Views</div><strong>{sumNullable(posts, 'views')}</strong></div>
              <div><div className="field-label">Likes</div><strong>{sumNullable(posts, 'likes')}</strong></div>
              <div><div className="field-label">Comments</div><strong>{sumNullable(posts, 'comments')}</strong></div>
              <div><div className="field-label">Shares</div><strong>{sumNullable(posts, 'shares')}</strong></div>
              <div><div className="field-label">Saves</div><strong>{sumNullable(posts, 'saves')}</strong></div>
              <div><div className="field-label">Reach</div><strong>{sumNullable(posts, 'reach')}</strong></div>
            </div>
            {bestTimeLabel && (
              <p className="field-hint" style={{ marginTop: '0.75rem' }}>
                Best posting time (local): <strong>{bestTimeLabel}</strong>
              </p>
            )}
          </section>

          {followers.length > 0 && (
            <section className="card stack" aria-label="Followers over time">
              <h2>Followers over time</h2>
              <div className="stack">
                {followers.slice(-7).map((f) => (
                  <div key={`${f.platform}-${f.metric_date}`} className="account-row">
                    <span>{f.metric_date} ({f.platform})</span>
                    <strong>{fmt(f.followers_count)}</strong>
                  </div>
                ))}
              </div>
            </section>
          )}

          {bestReels.length > 0 && (
            <section className="card stack" aria-label="Best Reels">
              <h2>Best Reels</h2>
              {bestReels.map((p) => (
                <div key={p.id} className="account-row">
                  <span>{p.platform} · {p.external_post_id}</span>
                  <strong>{fmt(p.views)} views</strong>
                </div>
              ))}
            </section>
          )}

          {suggestion && (
            <section className="card stack" aria-label="AI suggestions">
              <h2>Suggestions ({suggestion.model_used})</h2>
              <p>{suggestion.summary}</p>
              <div className="stack">
                {suggestion.suggestions.map((s, idx) => (
                  <div key={idx} className="banner stack">
                    <strong>{s.title}</strong>
                    <p className="field-hint">{s.reason}</p>
                    <div>
                      <button
                        type="button"
                        className="btn btn-secondary"
                        onClick={() => navigate(`/create?topic=${encodeURIComponent(s.idea_topic)}`)}
                      >
                        Use this idea
                      </button>
                    </div>
                  </div>
                ))}
              </div>
            </section>
          )}

          <section className="card stack" aria-label="All Reels">
            <h2>Reels</h2>
            <div style={{ overflowX: 'auto' }}>
              <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: '0.875rem' }}>
                <thead>
                  <tr>
                    <th align="left">Platform</th>
                    <th align="right">Views</th>
                    <th align="right">Likes</th>
                    <th align="right">Comments</th>
                    <th align="right">Shares</th>
                    <th align="right">Saves</th>
                    <th align="right">Reach</th>
                  </tr>
                </thead>
                <tbody>
                  {posts.map((p) => (
                    <tr key={p.id}>
                      <td>{p.permalink ? <a href={p.permalink} target="_blank" rel="noreferrer">{p.platform}</a> : p.platform}</td>
                      <td align="right">{fmt(p.views)}</td>
                      <td align="right">{fmt(p.likes)}</td>
                      <td align="right">{fmt(p.comments)}</td>
                      <td align="right">{fmt(p.shares)}</td>
                      <td align="right">{fmt(p.saves)}</td>
                      <td align="right">{fmt(p.reach)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </section>
        </div>
      )}
    </div>
  );
}
