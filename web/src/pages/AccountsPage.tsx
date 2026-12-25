import { useCallback, useEffect, useState } from 'react';
import { useSearchParams } from 'react-router-dom';
import { AccountDataCard } from '../components/AccountDataCard';
import { IconInstagram, IconYouTube } from '../components/Icons';
import { ErrorBanner, LoadingState } from '../components/StateBlocks';
import {
  connectSocialAccount,
  disconnectSocialAccount,
  listSocialAccounts,
  updateYouTubePrivacy,
  type SocialAccountRow,
} from '../lib/functionsClient';

type Platform = 'instagram' | 'youtube';

const PLATFORM_META: Array<{ id: Platform; name: string; Icon: typeof IconInstagram }> = [
  { id: 'instagram', name: 'Instagram', Icon: IconInstagram },
  { id: 'youtube', name: 'YouTube', Icon: IconYouTube },
];

function expiryWarning(expiresAt: string | null): string | null {
  if (!expiresAt) return null;
  const ms = new Date(expiresAt).getTime() - Date.now();
  const days = Math.floor(ms / 86400000);
  if (ms <= 0) return 'Expired — reconnect now';
  if (days <= 7) return `Expires in ${Math.max(1, days)} day${days === 1 ? '' : 's'}`;
  return null;
}

export function AccountsPage() {
  const [searchParams] = useSearchParams();
  const [accounts, setAccounts] = useState<SocialAccountRow[]>([]);
  const [configured, setConfigured] = useState({ instagram: false, youtube: false });
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const data = await listSocialAccounts();
      setAccounts(data.accounts ?? []);
      setConfigured(data.configured ?? { instagram: false, youtube: false });
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not load accounts.');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    const oauthState = searchParams.get('oauth');
    const platform = searchParams.get('platform');
    if (oauthState === 'connected') {
      setNotice(`${platform === 'youtube' ? 'YouTube' : 'Instagram'} connected.`);
    } else if (oauthState === 'cancelled') {
      setNotice('Connection was cancelled.');
    } else if (oauthState === 'error') {
      setError('Could not finish connecting that account. Please try again.');
    }
    void load();
  }, [load, searchParams]);

  const handleConnect = async (platform: Platform) => {
    setBusy(`connect-${platform}`);
    setError(null);
    setNotice(null);
    try {
      const res = await connectSocialAccount(platform, '/accounts');
      if (!res.configured || !res.authorize_url) {
        setNotice(res.message || 'Not set up yet');
        return;
      }
      window.location.assign(res.authorize_url);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not start connection.');
    } finally {
      setBusy(null);
    }
  };

  const handleDisconnect = async (platform: Platform) => {
    setBusy(`disconnect-${platform}`);
    setError(null);
    setNotice(null);
    try {
      await disconnectSocialAccount(platform);
      setNotice(`${platform === 'youtube' ? 'YouTube' : 'Instagram'} disconnected.`);
      await load();
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not disconnect.');
    } finally {
      setBusy(null);
    }
  };

  const handlePrivacyChange = async (value: 'private' | 'unlisted' | 'public') => {
    setBusy('privacy');
    setError(null);
    try {
      await updateYouTubePrivacy(value);
      setAccounts((prev) =>
        prev.map((a) => (a.platform === 'youtube' ? { ...a, privacy_default: value } : a)),
      );
      setNotice(`Default YouTube privacy set to ${value}.`);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not update privacy.');
    } finally {
      setBusy(null);
    }
  };

  return (
    <div className="stack-lg">
      <div className="page-header">
        <div>
          <h1>Accounts</h1>
          <p className="page-desc">Connect Instagram (Business or Creator) and YouTube to publish approved Reels.</p>
        </div>
      </div>

      {notice && <div className="banner" role="status">{notice}</div>}
      {error && <div className="banner banner-error" role="alert">{error}</div>}

      {loading ? (
        <LoadingState label="Loading connected accounts…" />
      ) : error && accounts.length === 0 ? (
        <ErrorBanner message={error} />
      ) : (
        <div className="stack">
          {PLATFORM_META.map(({ id, name, Icon }) => {
            const acct = accounts.find((a) => a.platform === id);
            const isConnected = acct?.status === 'connected';
            const needsReconnect = acct?.status === 'reconnect_needed';
            const warn = isConnected ? expiryWarning(acct?.token_expires_at ?? null) : null;
            const isReady = configured[id];

            return (
              <section key={id} className="card stack" aria-labelledby={`account-${id}`}>
                <div className="account-row" style={{ flexWrap: 'wrap', gap: '0.75rem' }}>
                  <div className="account-info">
                    <div className="account-icon">
                      <Icon />
                    </div>
                    <div>
                      <h2 id={`account-${id}`}>{name}</h2>
                      {!isReady && !isConnected ? (
                        <p className="account-status">Not set up yet</p>
                      ) : isConnected ? (
                        <p className="account-status">
                          Connected{acct.username ? ` as @${acct.username.replace(/^@/, '')}` : ''}
                        </p>
                      ) : needsReconnect ? (
                        <p className="account-status">Reconnect needed</p>
                      ) : (
                        <p className="account-status">Not connected</p>
                      )}
                      {warn && <p className="field-hint" role="status">{warn}</p>}
                      {needsReconnect && acct?.last_error && (
                        <p className="field-hint">{acct.last_error}</p>
                      )}
                    </div>
                  </div>

                  <div className="btn-row">
                    {isReady && (
                      <button
                        type="button"
                        id={`connect-${id}-btn`}
                        className={isConnected ? 'btn btn-secondary' : 'btn btn-primary'}
                        disabled={busy !== null}
                        onClick={() => void handleConnect(id)}
                      >
                        {busy === `connect-${id}`
                          ? 'Opening…'
                          : isConnected || needsReconnect
                            ? 'Reconnect'
                            : 'Connect'}
                      </button>
                    )}
                    {(isConnected || needsReconnect) && (
                      <button
                        type="button"
                        id={`disconnect-${id}-btn`}
                        className="btn btn-secondary"
                        disabled={busy !== null}
                        onClick={() => void handleDisconnect(id)}
                      >
                        {busy === `disconnect-${id}` ? 'Removing…' : 'Disconnect'}
                      </button>
                    )}
                  </div>
                </div>

                {id === 'youtube' && isConnected && (
                  <div className="field">
                    <label className="field-label" htmlFor="yt-privacy-select">
                      Default upload privacy
                    </label>
                    <select
                      id="yt-privacy-select"
                      className="input"
                      value={acct.privacy_default || 'private'}
                      disabled={busy !== null}
                      onChange={(e) =>
                        void handlePrivacyChange(e.target.value as 'private' | 'unlisted' | 'public')
                      }
                    >
                      <option value="private">Private (default)</option>
                      <option value="unlisted">Unlisted</option>
                      <option value="public">Public</option>
                    </select>
                  </div>
                )}
              </section>
            );
          })}
        </div>
      )}

      <AccountDataCard />
    </div>
  );
}
