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

  if (
    code === 'access_denied' ||
    msg.includes('access_denied') ||
    msg.includes('user cancelled') ||
    msg.includes('user canceled') ||
    msg.includes('popup closed')
  ) {
    return 'Google sign-in was cancelled. You can try again whenever you are ready.';
  }

  if (
    code === 'provider_disabled' ||
    msg.includes('unsupported provider') ||
    msg.includes('provider is not enabled')
  ) {
    return 'Google sign-in is not turned on yet. Please use your email and password.';
  }

  if (
    code === 'identity_already_exists' ||
    code === 'email_exists' ||
    msg.includes('identity is already linked') ||
    msg.includes('manual linking') ||
    msg.includes('already linked to another user')
  ) {
    return 'An account with this email already exists. Log in with your email and password first.';
  }

  if (
    code === 'bad_oauth_callback' ||
    code === 'bad_oauth_state' ||
    code === 'flow_state_expired' ||
    code === 'flow_state_not_found' ||
    msg.includes('invalid flow state') ||
    msg.includes('oauth state')
  ) {
    return 'The Google sign-in link expired or could not be verified. Please try again.';
  }

  if (msg.includes('failed to fetch') || msg.includes('network')) {
    return 'Could not reach the server. Check your internet connection and try again.';
  }

  if (rawMessage.trim()) {
    return rawMessage.trim();
  }

  return 'Something went wrong. Please try again.';
}

export function readOAuthErrorFromUrl(search: string, hash: string): string {
  const query = new URLSearchParams(search.startsWith('?') ? search.slice(1) : search);
  const hashClean = hash.startsWith('#') ? hash.slice(1) : hash;
  const hashParams = new URLSearchParams(hashClean);

  const errorCode = query.get('error_code') || hashParams.get('error_code') || query.get('error') || hashParams.get('error') || '';
  const errorDesc = query.get('error_description') || hashParams.get('error_description') || '';

  if (!errorCode && !errorDesc) {
    return '';
  }
  return formatAuthError({ code: errorCode, message: errorDesc || errorCode });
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
