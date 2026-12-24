import { useState, type FormEvent } from 'react';
import { Link, useNavigate } from 'react-router-dom';
import { useAuth } from '../lib/auth';
import { formatAuthError } from '../lib/authErrors';
import { AuthLayout } from '../components/AuthLayout';
import { ErrorBanner, InfoBanner, LoadingState, SuccessBanner } from '../components/StateBlocks';

export function ResetPasswordPage() {
  const { user, loading, updatePassword } = useAuth();
  const navigate = useNavigate();

  const [password, setPassword] = useState('');
  const [confirm, setConfirm] = useState('');
  const [error, setError] = useState('');
  const [success, setSuccess] = useState('');
  const [submitting, setSubmitting] = useState(false);

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault();
    setError('');
    setSuccess('');

    if (password.length < 8) {
      setError('New password must be at least 8 characters.');
      return;
    }
    if (password !== confirm) {
      setError('Passwords do not match.');
      return;
    }

    setSubmitting(true);
    try {
      await updatePassword(password);
      setSuccess('Your password has been updated.');
      setTimeout(() => navigate('/', { replace: true }), 800);
    } catch (err) {
      setError(formatAuthError(err));
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <AuthLayout
      title="Set new password"
      subtitle="Choose a new password for your account."
      footer={
        <span>
          <Link to={user ? '/' : '/login'}>{user ? 'Back to Home' : 'Back to log in'}</Link>
        </span>
      }
    >
      {loading ? (
        <LoadingState label="Checking reset link…" />
      ) : !user ? (
        <div className="form">
          <InfoBanner message="Open the password reset link from your email first, then set your new password here." />
          <Link to="/forgot-password" className="btn btn-secondary btn-full">
            Request a reset link
          </Link>
        </div>
      ) : (
        <form className="form" onSubmit={handleSubmit} noValidate>
          {error && <ErrorBanner message={error} />}
          {success && <SuccessBanner message={success} />}

          <div className="field">
            <label className="field-label" htmlFor="reset-password">
              New password
            </label>
            <input
              id="reset-password"
              className="input"
              type="password"
              autoComplete="new-password"
              placeholder="At least 8 characters"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              required
            />
          </div>

          <div className="field">
            <label className="field-label" htmlFor="reset-confirm">
              Confirm new password
            </label>
            <input
              id="reset-confirm"
              className="input"
              type="password"
              autoComplete="new-password"
              placeholder="Re-enter your new password"
              value={confirm}
              onChange={(e) => setConfirm(e.target.value)}
              required
            />
          </div>

          <button
            id="reset-submit"
            type="submit"
            className="btn btn-primary btn-full"
            disabled={submitting}
          >
            {submitting ? 'Saving…' : 'Update password'}
          </button>
        </form>
      )}
    </AuthLayout>
  );
}
