import { Link, Navigate, useLocation } from 'react-router-dom';
import { useAuth } from '../lib/auth';
import { readOAuthErrorFromUrl } from '../lib/authErrors';
import { AuthLayout } from '../components/AuthLayout';
import { ErrorBanner, LoadingState } from '../components/StateBlocks';

export function AuthCallbackPage() {
  const { user, loading } = useAuth();
  const location = useLocation();
  const oauthError = readOAuthErrorFromUrl(location.search, location.hash);

  if (oauthError) {
    return (
      <AuthLayout
        title="Sign-in failed"
        subtitle="We could not finish signing you in with Google."
        footer={<Link to="/login">Back to Log in</Link>}
      >
        <ErrorBanner message={oauthError} />
        <Link to="/login" className="btn btn-primary btn-full">
          Return to Log in
        </Link>
      </AuthLayout>
    );
  }

  if (user) {
    return <Navigate to="/" replace />;
  }

  if (loading) {
    return (
      <AuthLayout
        title="Completing sign-in"
        subtitle="Checking your Google session…"
      >
        <LoadingState label="Signing you in…" />
      </AuthLayout>
    );
  }

  return (
    <AuthLayout
      title="No active session"
      subtitle="That sign-in link has expired or was already used."
      footer={<Link to="/login">Back to Log in</Link>}
    >
      <ErrorBanner message="Could not complete Google sign-in. Please try logging in again." />
      <Link to="/login" className="btn btn-primary btn-full">
        Go to Log in
      </Link>
    </AuthLayout>
  );
}
