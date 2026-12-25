import { useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { deleteAccount, exportAccountData } from '../lib/functionsClient';
import { useAuth } from '../lib/auth';

export function AccountDataCard() {
  const { signOut } = useAuth();
  const navigate = useNavigate();
  const [confirmText, setConfirmText] = useState('');
  const [busy, setBusy] = useState<'export' | 'delete' | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const handleExport = async () => {
    setBusy('export');
    setError(null);
    setNotice(null);
    try {
      const data = await exportAccountData();
      const blob = new Blob([JSON.stringify(data, null, 2)], { type: 'application/json' });
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = 'streamovate-data.json';
      a.click();
      URL.revokeObjectURL(url);
      setNotice('Your data export downloaded (without API keys or tokens).');
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not download your data.');
    } finally {
      setBusy(null);
    }
  };

  const handleDelete = async () => {
    setBusy('delete');
    setError(null);
    try {
      await deleteAccount(confirmText.trim());
      await signOut();
      navigate('/login', { replace: true });
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not delete your account.');
    } finally {
      setBusy(null);
    }
  };

  return (
    <section className="card stack" aria-label="Your data and account">
      <h2>Your data &amp; account</h2>
      {notice && <div className="banner" role="status">{notice}</div>}
      {error && <div className="banner banner-error" role="alert">{error}</div>}
      <div>
        <button
          type="button"
          id="export-data-btn"
          className="btn btn-secondary"
          disabled={busy !== null}
          onClick={() => void handleExport()}
        >
          {busy === 'export' ? 'Preparing…' : 'Download my data'}
        </button>
        <p className="field-hint">Downloads a JSON copy of your profile, settings, Reels, characters, and metrics (no keys or tokens).</p>
      </div>
      <div className="field">
        <label className="field-label" htmlFor="delete-confirm-input">
          Delete my account (type <code>DELETE MY ACCOUNT</code>)
        </label>
        <input
          id="delete-confirm-input"
          className="input"
          value={confirmText}
          onChange={(e) => setConfirmText(e.target.value)}
          placeholder="DELETE MY ACCOUNT"
        />
      </div>
      <div>
        <button
          type="button"
          id="delete-account-btn"
          className="btn btn-danger"
          disabled={confirmText.trim() !== 'DELETE MY ACCOUNT' || busy !== null}
          onClick={() => void handleDelete()}
        >
          {busy === 'delete' ? 'Deleting…' : 'Delete my account'}
        </button>
      </div>
    </section>
  );
}
