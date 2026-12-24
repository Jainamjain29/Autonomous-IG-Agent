export function formatAuthError(error: unknown): string {
  const rawMessage =
    typeof error === 'object' && error !== null && 'message' in error
      ? String((error as { message?: unknown }).message ?? '')
      : typeof error === 'string'
        ? error
        : '';
  const rawCode =
    typeof error === 'object' && error !== null && 'code' in error
      ? String((error as { code?: unknown }).code ?? '')
      : '';

  const msg = rawMessage.toLowerCase();
  const code = rawCode.toLowerCase();

  if (
    code === 'email_not_confirmed' ||
    msg.includes('email not confirmed') ||
    msg.includes('confirm your email')
  ) {
    return 'Your email is not confirmed yet. Open the confirmation link in your inbox, then log in.';
  }

  if (
    code === 'over_email_send_rate_limit' ||
    code === 'over_request_rate_limit' ||
    msg.includes('rate limit') ||
    msg.includes('email rate') ||
    msg.includes('too many requests') ||
    msg.includes('for security purposes, you can only request this after')
  ) {
    return 'Too many email requests right now. Please wait a few minutes before trying again.';
  }

  if (
    code === 'invalid_credentials' ||
    msg.includes('invalid login credentials') ||
    msg.includes('invalid password') ||
    msg.includes('wrong password')
  ) {
    return 'Wrong email or password. Please check your details and try again.';
  }

  if (
    code === 'user_already_exists' ||
    msg.includes('already registered') ||
    msg.includes('already exists')
  ) {
    return 'An account with this email already exists. Try logging in instead.';
  }

  if (code === 'weak_password' || msg.includes('password should be at least')) {
    return 'Please choose a stronger password (at least 8 characters).';
  }

  if (msg.includes('failed to fetch') || msg.includes('network')) {
    return 'Could not reach the server. Check your internet connection and try again.';
  }

  if (rawMessage.trim()) {
    return rawMessage.trim();
  }

  return 'Something went wrong. Please try again.';
}

export function formatDataError(error: unknown): string {
  if (typeof error === 'object' && error !== null && 'message' in error) {
    const msg = String((error as { message?: unknown }).message ?? '').trim();
    if (msg.toLowerCase().includes('only draft runs')) {
      return 'Only draft Reels can be edited or deleted.';
    }
    if (msg.toLowerCase().includes('failed to fetch')) {
      return 'Could not reach the database. Check your internet connection and try again.';
    }
    if (msg) return msg;
  }
  return 'Could not complete that request. Please try again.';
}
