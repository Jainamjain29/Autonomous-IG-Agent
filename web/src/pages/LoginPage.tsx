import { useState, type FormEvent } from 'react';
import { Link, Navigate, useLocation, useNavigate } from 'react-router-dom';
import { APP_NAME, GOOGLE_LOGIN_ENABLED } from '../config';
import { useAuth } from '../lib/auth';
import { formatAuthError, readOAuthErrorFromUrl } from '../lib/authErrors';
import { AuthLayout } from '../components/AuthLayout';
import { IconGoogle } from '../components/Icons';
import { ErrorBanner } from '../components/StateBlocks';

export function LoginPage() {
  const { user, signIn, signInWithGoogle } = useAuth();
  const navigate = useNavigate();
  const location = useLocation();

  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [error, setError] = useState(() =>
    readOAuthErrorFromUrl(location.search, location.hash),
  );
  const [submitting, setSubmitting] = useState(false);
  const [googleLoading, setGoogleLoading] = useState(false);

  if (user) {
    return <Navigate to="/" replace />;
  }

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault();
    setError('');
    if (!email.trim() || !password) {
      setError('Enter both your email and password.');
      return;
    }
    setSubmitting(true);
    try {
      await signIn(email, password);
      navigate('/', { replace: true });
    } catch (err) {
      setError(formatAuthError(err));
    } finally {
      setSubmitting(false);
    }
  };

  const handleGoogle = async () => {
    setError('');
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
      title="Log in"
      subtitle={`Continue to ${APP_NAME}.`}
      footer={
        <>
          <span>
            New here? <Link to="/signup">Create an account</Link>
          </span>
        </>
      }
    >
      <form className="form" onSubmit={handleSubmit} noValidate>
        {error && <ErrorBanner message={error} />}

        <div className="field">
          <label className="field-label" htmlFor="login-email">
            Email
          </label>
          <input
            id="login-email"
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
          <label className="field-label" htmlFor="login-password">
            Password
          </label>
          <input
            id="login-password"
            className="input"
            type="password"
            autoComplete="current-password"
            placeholder="Enter your password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            required
          />
        </div>

        <div className="inline-link-row">
          <Link to="/forgot-password">Forgot password?</Link>
        </div>

        <button
          id="login-submit"
          type="submit"
          className="btn btn-primary btn-full"
          disabled={submitting || googleLoading}
        >
          {submitting ? 'Logging in…' : 'Log in'}
        </button>

        {GOOGLE_LOGIN_ENABLED && (
          <>
            <div className="auth-divider" aria-hidden="true">
              <span>or</span>
            </div>
            <button
              id="login-google"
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
