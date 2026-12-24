import { useState, type FormEvent } from 'react';
import { Link } from 'react-router-dom';
import { useAuth } from '../lib/auth';
import { formatAuthError } from '../lib/authErrors';
import { AuthLayout } from '../components/AuthLayout';
import { ErrorBanner, SuccessBanner } from '../components/StateBlocks';

export function ForgotPasswordPage() {
  const { requestPasswordReset } = useAuth();
  const [email, setEmail] = useState('');
  const [error, setError] = useState('');
  const [success, setSuccess] = useState('');
  const [submitting, setSubmitting] = useState(false);

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault();
    setError('');
    setSuccess('');

    if (!email.trim() || !email.includes('@')) {
      setError('Enter the email address for your account.');
      return;
    }

    setSubmitting(true);
    try {
      await requestPasswordReset(email);
      setSuccess('If an account exists for that email, a password reset link is on its way.');
    } catch (err) {
      setError(formatAuthError(err));
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <AuthLayout
      title="Forgot password"
      subtitle="We will email you a link to set a new password."
      footer={
        <span>
          Remembered it? <Link to="/login">Back to log in</Link>
        </span>
      }
    >
      <form className="form" onSubmit={handleSubmit} noValidate>
        {error && <ErrorBanner message={error} />}
        {success && <SuccessBanner message={success} />}

        <div className="field">
          <label className="field-label" htmlFor="forgot-email">
            Email
          </label>
          <input
            id="forgot-email"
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

        <button
          id="forgot-submit"
          type="submit"
          className="btn btn-primary btn-full"
          disabled={submitting}
        >
          {submitting ? 'Sending link…' : 'Send reset link'}
        </button>
      </form>
    </AuthLayout>
  );
}
