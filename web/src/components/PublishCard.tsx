import { useCallback, useEffect, useState } from 'react';
import { Link } from 'react-router-dom';
import {
  listSocialAccounts,
  publishRun,
  resolveUnknownPublication,
  type SocialAccountRow,
} from '../lib/functionsClient';
import { supabase } from '../lib/supabase';
import type { RunRecord } from '../lib/types';

interface PublicationRow {
  platform: 'instagram' | 'youtube';
  status: 'pending' | 'publishing' | 'published' | 'failed' | 'unknown';
  external_post_id: string;
  permalink: string;
  error_message: string;
}

export function PublishCard({
  run,
  onChanged,
}: {
  run: RunRecord;
  onChanged: () => void | Promise<void>;
}) {
  const [accounts, setAccounts] = useState<SocialAccountRow[]>([]);
  const [pubs, setPubs] = useState<PublicationRow[]>([]);
  const [selected, setSelected] = useState<Array<'instagram' | 'youtube'>>([]);
  const [privacy, setPrivacy] = useState<'private' | 'unlisted' | 'public'>('private');
  const [confirming, setConfirming] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [permalinkInput, setPermalinkInput] = useState('');

  const load = useCallback(async () => {
    try {
      const [acctRes, pubRes] = await Promise.all([
        listSocialAccounts(),
        supabase
          .from('publications')
          .select('platform,status,external_post_id,permalink,error_message')
          .eq('run_id', run.id),
      ]);
      const connected = (acctRes.accounts ?? []).filter((a) => a.status === 'connected');
      setAccounts(connected);
      const yt = connected.find((a) => a.platform === 'youtube');
      if (yt?.privacy_default) setPrivacy(yt.privacy_default);
      setPubs((pubRes.data as PublicationRow[] | null) ?? []);
      const defaultSelected = connected
        .map((a) => a.platform)
        .filter((p) => run.platforms.includes(p));
      setSelected(defaultSelected.length ? defaultSelected : connected.map((a) => a.platform));
    } catch {
      // Non-fatal: publish button stays disabled until loaded.
    }
  }, [run.id, run.platforms]);

  useEffect(() => {
    void load();
  }, [load]);

  const toggle = (p: 'instagram' | 'youtube') => {
    setSelected((prev) => (prev.includes(p) ? prev.filter((x) => x !== p) : [...prev, p]));
  };

  const handlePublish = async () => {
    setBusy(true);
    setError(null);
    try {
      await publishRun({
        run_id: run.id,
        platforms: selected,
        youtube_privacy: privacy,
      });
      setConfirming(false);
      await load();
      await onChanged();
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not start publish.');
    } finally {
      setBusy(false);
    }
  };

  const handleResolve = async (
    platform: 'instagram' | 'youtube',
    resolution: 'posted' | 'retry',
  ) => {
    setBusy(true);
    setError(null);
    try {
      await resolveUnknownPublication({
        run_id: run.id,
        platform,
        resolution,
        permalink: resolution === 'posted' ? permalinkInput.trim() || undefined : undefined,
      });
      setPermalinkInput('');
      await load();
      await onChanged();
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not update publish status.');
    } finally {
      setBusy(false);
    }
  };

  const unknownPubs = pubs.filter((p) => p.status === 'unknown');
  const publishedPubs = pubs.filter((p) => p.status === 'published');
  const isApproved = run.status === 'APPROVED';

  return (
    <section className="card stack" aria-label="Publish">
      <h2>Publish</h2>
      {error && <div className="banner banner-error" role="alert">{error}</div>}

      {publishedPubs.length > 0 && (
        <div className="stack">
          {publishedPubs.map((p) => (
            <div key={p.platform} className="banner" role="status">
              Published on {p.platform === 'instagram' ? 'Instagram' : 'YouTube'}
              {p.permalink ? (
                <>
                  {' · '}
                  <a href={p.permalink} target="_blank" rel="noreferrer">
                    View live post
                  </a>
                </>
              ) : null}
            </div>
          ))}
        </div>
      )}

      {unknownPubs.map((p) => (
        <div key={p.platform} className="banner banner-error stack" role="alert">
          <p>
            <strong>Check {p.platform === 'instagram' ? 'Instagram' : 'YouTube'} first.</strong>{' '}
            The upload timed out or dropped, so it may already be live. It will never retry by itself.
          </p>
          <input
            type="url"
            className="input"
            placeholder="Paste live link (optional)"
            value={permalinkInput}
            onChange={(e) => setPermalinkInput(e.target.value)}
          />
          <div className="btn-row">
            <button
              type="button"
              className="btn btn-primary"
              disabled={busy}
              onClick={() => void handleResolve(p.platform, 'posted')}
            >
              It was posted
            </button>
            <button
              type="button"
              className="btn btn-secondary"
              disabled={busy}
              onClick={() => void handleResolve(p.platform, 'retry')}
            >
              Try again
            </button>
          </div>
        </div>
      ))}

      {run.status === 'PUBLISHING' && (
        <p className="field-hint">Publishing now… you can refresh in a moment.</p>
      )}

      {isApproved && unknownPubs.length === 0 && (
        accounts.length === 0 ? (
          <p className="field-hint">
            <Link to="/accounts">Connect Instagram or YouTube in Accounts</Link> to publish this approved Reel.
          </p>
        ) : (
          <div className="stack">
            <div className="btn-row" style={{ flexWrap: 'wrap' }}>
              {accounts.map((a) => {
                const alreadyDone = pubs.some((p) => p.platform === a.platform && p.status === 'published');
                return (
                  <label key={a.platform} className="checkbox-row">
                    <input
                      type="checkbox"
                      checked={selected.includes(a.platform) && !alreadyDone}
                      disabled={alreadyDone || busy}
                      onChange={() => toggle(a.platform)}
                    />
                    <span>
                      {a.platform === 'instagram' ? 'Instagram' : 'YouTube'}
                      {a.username ? ` (@${a.username.replace(/^@/, '')})` : ''}
                      {alreadyDone ? ' — Published' : ''}
                    </span>
                  </label>
                );
              })}
            </div>

            {selected.includes('youtube') && (
              <div className="field">
                <label className="field-label" htmlFor="publish-yt-privacy">YouTube privacy</label>
                <select
                  id="publish-yt-privacy"
                  className="input"
                  value={privacy}
                  onChange={(e) => setPrivacy(e.target.value as 'private' | 'unlisted' | 'public')}
                >
                  <option value="private">Private</option>
                  <option value="unlisted">Unlisted</option>
                  <option value="public">Public</option>
                </select>
              </div>
            )}

            {!confirming ? (
              <button
                type="button"
                id="publish-open-confirm-btn"
                className="btn btn-primary"
                disabled={selected.length === 0 || busy}
                onClick={() => setConfirming(true)}
              >
                Publish
              </button>
            ) : (
              <div className="banner stack" role="region" aria-label="Confirm publish">
                <p>
                  Confirm publishing to{' '}
                  <strong>
                    {selected.map((p) => (p === 'instagram' ? 'Instagram' : `YouTube (${privacy})`)).join(' & ')}
                  </strong>
                  ?
                </p>
                <div className="btn-row">
                  <button
                    type="button"
                    id="publish-confirm-btn"
                    className="btn btn-primary"
                    disabled={busy}
                    onClick={() => void handlePublish()}
                  >
                    {busy ? 'Starting…' : 'Confirm Publish'}
                  </button>
                  <button
                    type="button"
                    className="btn btn-secondary"
                    disabled={busy}
                    onClick={() => setConfirming(false)}
                  >
                    Cancel
                  </button>
                </div>
              </div>
            )}
          </div>
        )
      )}

      {!isApproved && run.status === 'PENDING_APPROVAL' && (
        <p className="field-hint">Approve this Reel first to unlock publishing.</p>
      )}
    </section>
  );
}
