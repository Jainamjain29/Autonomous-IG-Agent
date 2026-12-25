import { createHash, randomBytes } from 'node:crypto';

export type SocialPlatform = 'instagram' | 'youtube';

export const IG_GRAPH_VERSION = 'v26.0';
export const IG_SCOPES = [
  'instagram_business_basic',
  'instagram_business_content_publish',
  'instagram_business_manage_insights',
] as const;

export const YT_SCOPES = [
  'https://www.googleapis.com/auth/youtube.upload',
  'https://www.googleapis.com/auth/youtube.readonly',
] as const;

export const OAUTH_STATE_TTL_MS = 10 * 60 * 1000;

export function generateOAuthState(): { state: string; stateHash: string } {
  const state = randomBytes(32).toString('base64url');
  return { state, stateHash: hashOAuthState(state) };
}

export function hashOAuthState(state: string): string {
  return createHash('sha256').update(state, 'utf8').digest('hex');
}

export function sanitizeRedirectPath(raw: string | undefined | null): string {
  const value = (raw ?? '').trim();
  if (
    !value ||
    !value.startsWith('/') ||
    value.startsWith('//') ||
    value.includes('\\') ||
    value.includes('://')
  ) {
    return '/accounts';
  }
  return value;
}

export function getCallbackUrl(siteOrigin: string, platform: SocialPlatform): string {
  const base = siteOrigin.replace(/\/+$/, '');
  return `${base}/.netlify/functions/oauth-callback?platform=${platform}`;
}

export function buildInstagramAuthorizeUrl(params: {
  clientId: string;
  redirectUri: string;
  state: string;
}): string {
  const u = new URL('https://www.instagram.com/oauth/authorize');
  u.searchParams.set('enable_fb_login', '0');
  u.searchParams.set('force_authentication', '1');
  u.searchParams.set('client_id', params.clientId);
  u.searchParams.set('redirect_uri', params.redirectUri);
  u.searchParams.set('response_type', 'code');
  u.searchParams.set('scope', IG_SCOPES.join(','));
  u.searchParams.set('state', params.state);
  return u.toString();
}

export function buildYouTubeAuthorizeUrl(params: {
  clientId: string;
  redirectUri: string;
  state: string;
}): string {
  const u = new URL('https://accounts.google.com/o/oauth2/v2/auth');
  u.searchParams.set('client_id', params.clientId);
  u.searchParams.set('redirect_uri', params.redirectUri);
  u.searchParams.set('response_type', 'code');
  u.searchParams.set('scope', YT_SCOPES.join(' '));
  u.searchParams.set('access_type', 'offline');
  u.searchParams.set('prompt', 'consent');
  u.searchParams.set('include_granted_scopes', 'true');
  u.searchParams.set('state', params.state);
  return u.toString();
}

export interface ExchangedSocialAccount {
  externalId: string;
  username: string;
  accessToken: string;
  refreshToken: string;
  expiresAt: string | null;
  scopes: string[];
}

export async function exchangeInstagramCode(params: {
  code: string;
  clientId: string;
  clientSecret: string;
  redirectUri: string;
  fetchFn?: typeof fetch;
}): Promise<ExchangedSocialAccount> {
  const fetchImpl = params.fetchFn ?? fetch;
  // Meta appends "#_" to the OAuth code on redirect; strip it.
  const cleanCode = params.code.replace(/#_$/, '').trim();
  if (!cleanCode) {
    throw new Error('Missing Instagram authorization code.');
  }

  const form = new URLSearchParams({
    client_id: params.clientId,
    client_secret: params.clientSecret,
    grant_type: 'authorization_code',
    redirect_uri: params.redirectUri,
    code: cleanCode,
  });

  const shortResp = await fetchImpl('https://api.instagram.com/oauth/access_token', {
    method: 'POST',
    headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
    body: form.toString(),
  });
  if (!shortResp.ok) {
    throw new Error(`Instagram code exchange failed (HTTP ${shortResp.status}).`);
  }
  const shortJson = (await shortResp.json()) as {
    access_token?: string;
    user_id?: string | number;
    permissions?: string[] | string;
    data?: Array<{
      access_token?: string;
      user_id?: string | number;
      permissions?: string[] | string;
    }>;
  };
  const first = Array.isArray(shortJson.data) ? shortJson.data[0] : shortJson;
  const shortToken = String(first?.access_token ?? '').trim();
  if (!shortToken) {
    throw new Error('Instagram did not return an access token.');
  }

  const rawPerms = first?.permissions;
  const perms = Array.isArray(rawPerms)
    ? rawPerms.map(String)
    : typeof rawPerms === 'string'
      ? rawPerms.split(',').map((s) => s.trim()).filter(Boolean)
      : [...IG_SCOPES];

  // Exchange short-lived (1h) token for long-lived (60d) token.
  const llUrl = new URL('https://graph.instagram.com/access_token');
  llUrl.searchParams.set('grant_type', 'ig_exchange_token');
  llUrl.searchParams.set('client_secret', params.clientSecret);
  llUrl.searchParams.set('access_token', shortToken);
  const llResp = await fetchImpl(llUrl.toString());
  if (!llResp.ok) {
    throw new Error(`Instagram long-lived token exchange failed (HTTP ${llResp.status}).`);
  }
  const llJson = (await llResp.json()) as { access_token?: string; expires_in?: number };
  const longToken = String(llJson.access_token ?? '').trim();
  if (!longToken) {
    throw new Error('Instagram did not return a long-lived token.');
  }
  const expiresIn = Number(llJson.expires_in ?? 60 * 86400);
  const expiresAt = new Date(Date.now() + expiresIn * 1000).toISOString();

  // Fetch Instagram professional account user_id and username.
  const meUrl = new URL(`https://graph.instagram.com/${IG_GRAPH_VERSION}/me`);
  meUrl.searchParams.set('fields', 'user_id,username');
  meUrl.searchParams.set('access_token', longToken);
  const meResp = await fetchImpl(meUrl.toString());
  if (!meResp.ok) {
    throw new Error(`Instagram profile lookup failed (HTTP ${meResp.status}).`);
  }
  const meJson = (await meResp.json()) as {
    user_id?: string | number;
    id?: string | number;
    username?: string;
  };
  const externalId = String(meJson.user_id ?? meJson.id ?? first?.user_id ?? '').trim();
  const username = String(meJson.username ?? '').trim();
  if (!externalId) {
    throw new Error('Instagram profile lookup returned no user ID.');
  }

  return {
    externalId,
    username,
    accessToken: longToken,
    refreshToken: '',
    expiresAt,
    scopes: perms,
  };
}

export async function exchangeYouTubeCode(params: {
  code: string;
  clientId: string;
  clientSecret: string;
  redirectUri: string;
  fetchFn?: typeof fetch;
}): Promise<ExchangedSocialAccount> {
  const fetchImpl = params.fetchFn ?? fetch;
  const form = new URLSearchParams({
    code: params.code.trim(),
    client_id: params.clientId,
    client_secret: params.clientSecret,
    redirect_uri: params.redirectUri,
    grant_type: 'authorization_code',
  });
  const tokResp = await fetchImpl('https://oauth2.googleapis.com/token', {
    method: 'POST',
    headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
    body: form.toString(),
  });
  if (!tokResp.ok) {
    throw new Error(`Google token exchange failed (HTTP ${tokResp.status}).`);
  }
  const tokJson = (await tokResp.json()) as {
    access_token?: string;
    refresh_token?: string;
    expires_in?: number;
    scope?: string;
  };
  const accessToken = String(tokJson.access_token ?? '').trim();
  const refreshToken = String(tokJson.refresh_token ?? '').trim();
  if (!accessToken) {
    throw new Error('Google did not return an access token.');
  }
  const expiresAt = tokJson.expires_in
    ? new Date(Date.now() + Number(tokJson.expires_in) * 1000).toISOString()
    : null;
  const scopes = tokJson.scope ? tokJson.scope.split(' ').filter(Boolean) : [...YT_SCOPES];

  const chResp = await fetchImpl(
    'https://www.googleapis.com/youtube/v3/channels?part=snippet&mine=true',
    { headers: { Authorization: `Bearer ${accessToken}` } },
  );
  if (!chResp.ok) {
    throw new Error(`YouTube channel lookup failed (HTTP ${chResp.status}).`);
  }
  const chJson = (await chResp.json()) as {
    items?: Array<{ id?: string; snippet?: { title?: string; customUrl?: string } }>;
  };
  const ch = chJson.items?.[0];
  const externalId = String(ch?.id ?? '').trim();
  const username = String(ch?.snippet?.customUrl ?? ch?.snippet?.title ?? '').trim();

  return {
    externalId,
    username,
    accessToken,
    refreshToken,
    expiresAt,
    scopes,
  };
}
