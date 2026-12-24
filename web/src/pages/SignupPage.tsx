import { useState, type FormEvent } from 'react';
import { Link, Navigate, useLocation, useNavigate } from 'react-router-dom';
import { APP_NAME, GOOGLE_LOGIN_ENABLED } from '../config';
import { useAuth } from '../lib/auth';
import { formatAuthError, readOAuthErrorFromUrl } from '../lib/authErrors';
import { AuthLayout } from '../components/AuthLayout';
import { IconGoogle } from '../components/Icons';
import { ErrorBanner, SuccessBanner } from '../components/StateBlocks';

export function SignupPage() {
  const { user, signUp, signInWithGoogle } = useAuth();
  const navigate = useNavigate();
  const location = useLocation();

  const [displayName, setDisplayName] = useState('');
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [error, setError] = useState(() =>
    readOAuthErrorFromUrl(location.search, location.hash),
  );
  const [success, setSuccess] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const [googleLoading, setGoogleLoading] = useState(false);

  if (user) {
    return <Navigate to="/" replace />;
  }

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault();
    setError('');
    setSuccess('');

    if (!displayName.trim()) {
      setError('Enter a name for your profile.');
      return;
    }
    if (!email.trim() || !email.includes('@')) {
      setError('Enter a valid email address.');
      return;
    }
    if (password.length < 8) {
      setError('Password must be at least 8 characters.');
      return;
    }

    setSubmitting(true);
    try {
      const { needsEmailConfirmation } = await signUp(email, password, displayName);
      if (needsEmailConfirmation) {
        setSuccess('Account created. Check your inbox to confirm your email before logging in.');
      } else {
        navigate('/', { replace: true });
      }
    } catch (err) {
      setError(formatAuthError(err));
    } finally {
      setSubmitting(false);
    }
  };

  const handleGoogle = async () => {
    setError('');
    setSuccess('');
    setGoogleLoading(true);
    try {
      await signInWithGoogle();
    } catch (err) {
      setError(formatAuthError(err));
      setGoogleLoading(false);
    }
  };

  return (
    <AuthLayout
      title="Create account"
      subtitle={`Start drafting Reels in ${APP_NAME}.`}
      footer={
        <span>
          Already have an account? <Link to="/login">Log in</Link>
        </span>
      }
    >
      <form className="form" onSubmit={handleSubmit} noValidate>
        {error && <ErrorBanner message={error} />}
        {success && <SuccessBanner message={success} />}

        <div className="field">
          <label className="field-label" htmlFor="signup-name">
            Display name
          </label>
          <input
            id="signup-name"
            className="input"
            type="text"
            autoComplete="name"
            placeholder="Jainam"
            value={displayName}
            onChange={(e) => setDisplayName(e.target.value)}
            required
          />
        </div>

        <div className="field">
          <label className="field-label" htmlFor="signup-email">
            Email
          </label>
          <input
            id="signup-email"
            className="input"
            type="email"
            autoComplete="email"
            inputMode="email"
            placeholder="you@example.com"
            value={email}
            onChange={(e) => setEmail(e.target.value)}
            required
          />
        </div>

        <div className="field">
          <label className="field-label" htmlFor="signup-password">
            Password
          </label>
          <input
            id="signup-password"
            className="input"
            type="password"
            autoComplete="new-password"
            placeholder="At least 8 characters"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            required
          />
        </div>

        <button
          id="signup-submit"
          type="submit"
          className="btn btn-primary btn-full"
          disabled={submitting || googleLoading}
        >
          {submitting ? 'Creating account…' : 'Sign up'}
        </button>

        {GOOGLE_LOGIN_ENABLED && (
          <>
            <div className="auth-divider" aria-hidden="true">
              <span>or</span>
            </div>
            <button
              id="signup-google"
              type="button"
              className="btn btn-google btn-full"
              onClick={handleGoogle}
              disabled={submitting || googleLoading}
            >
              <IconGoogle />
              <span>{googleLoading ? 'Connecting to Google…' : 'Continue with Google'}</span>
            </button>
          </>
        )}
      </form>
    </AuthLayout>
  );
}
