import { getConfig, getSiteOrigin } from './_lib/config';
import { encryptFernet } from './_lib/fernet';
import {
  exchangeInstagramCode,
  exchangeYouTubeCode,
  getCallbackUrl,
  hashOAuthState,
  sanitizeRedirectPath,
  type SocialPlatform,
} from './_lib/socialOAuth';

export interface OAuthCallbackDeps {
  env?: NodeJS.ProcessEnv;
  fetchFn?: typeof fetch;
}

function redirectTo(origin: string, path: string, params: Record<string, string>): Response {
  const safePath = sanitizeRedirectPath(path);
  const target = new URL(safePath, origin);
  for (const [k, v] of Object.entries(params)) {
    target.searchParams.set(k, v);
  }
  return new Response(null, {
    status: 302,
    headers: {
      Location: target.toString(),
      'Cache-Control': 'no-store',
    },
  });
}

export function createOAuthCallbackHandler(deps: OAuthCallbackDeps = {}) {
  return async (req: Request): Promise<Response> => {
    const env = deps.env ?? process.env;
    const config = getConfig(env);
    const origin = getSiteOrigin(req, env);
    const url = new URL(req.url);
    const platform = String(url.searchParams.get('platform') ?? '').trim().toLowerCase() as SocialPlatform;

    if (platform !== 'instagram' && platform !== 'youtube') {
      return redirectTo(origin, '/accounts', { oauth: 'error', reason: 'invalid_platform' });
    }
    if (url.searchParams.get('error')) {
      return redirectTo(origin, '/accounts', { oauth: 'cancelled', platform });
    }

    const code = String(url.searchParams.get('code') ?? '').trim();
    const state = String(url.searchParams.get('state') ?? '').trim();
    if (!code || !state) {
      return redirectTo(origin, '/accounts', { oauth: 'error', platform, reason: 'missing_params' });
    }
    if (!config.supabaseSecretKey || !config.settingsMasterKey) {
      return redirectTo(origin, '/accounts', { oauth: 'error', platform, reason: 'not_configured' });
    }

    const fetchImpl = deps.fetchFn ?? fetch;
    const restHeaders = {
      apikey: config.supabaseSecretKey,
      Authorization: `Bearer ${config.supabaseSecretKey}`,
      'Content-Type': 'application/json',
    };

    // Consume state atomically (single use, unexpired, matching platform).
    const stateHash = hashOAuthState(state);
    const stateResp = await fetchImpl(
      `${config.supabaseUrl}/rest/v1/rpc/consume_oauth_state`,
      {
        method: 'POST',
        headers: restHeaders,
        body: JSON.stringify({ p_state_hash: stateHash, p_platform: platform }),
      },
    );
    if (!stateResp.ok) {
      return redirectTo(origin, '/accounts', { oauth: 'error', platform, reason: 'state_check_failed' });
    }
    const rows = (await stateResp.json()) as Array<{
      user_id?: string;
      redirect_path?: string;
    }>;
    const matched = Array.isArray(rows) ? rows[0] : undefined;
    if (!matched?.user_id) {
      return redirectTo(origin, '/accounts', { oauth: 'error', platform, reason: 'invalid_or_expired_state' });
    }

    const redirectPath = sanitizeRedirectPath(matched.redirect_path);
    const callbackUrl = getCallbackUrl(origin, platform);

    try {
      const exchanged =
        platform === 'instagram'
          ? await (async () => {
              if (!config.igAppId || !config.igAppSecret) {
                throw new Error('Instagram app not configured.');
              }
              return exchangeInstagramCode({
                code,
                clientId: config.igAppId,
                clientSecret: config.igAppSecret,
                redirectUri: callbackUrl,
                fetchFn: fetchImpl,
              });
            })()
          : await (async () => {
              if (!config.googleClientId || !config.googleClientSecret) {
                throw new Error('Google app not configured.');
              }
              return exchangeYouTubeCode({
                code,
                clientId: config.googleClientId,
                clientSecret: config.googleClientSecret,
                redirectUri: callbackUrl,
                fetchFn: fetchImpl,
              });
            })();

      const accessCipher = encryptFernet(exchanged.accessToken, config.settingsMasterKey);
      const refreshCipher = exchanged.refreshToken
        ? encryptFernet(exchanged.refreshToken, config.settingsMasterKey)
        : '';

      const upsertBody: Record<string, unknown> = {
        user_id: matched.user_id,
        platform,
        external_id: exchanged.externalId,
        username: exchanged.username,
        access_token_ciphertext: accessCipher,
        token_expires_at: exchanged.expiresAt,
        token_refreshed_at: new Date().toISOString(),
        scopes: exchanged.scopes,
        status: 'connected',
        last_error: '',
        updated_at: new Date().toISOString(),
      };
      if (refreshCipher) {
        upsertBody.refresh_token_ciphertext = refreshCipher;
      }

      const saveResp = await fetchImpl(
        `${config.supabaseUrl}/rest/v1/social_accounts?on_conflict=user_id,platform`,
        {
          method: 'POST',
          headers: {
            ...restHeaders,
            Prefer: 'resolution=merge-duplicates,return=minimal',
          },
          body: JSON.stringify(upsertBody),
        },
      );
      if (!saveResp.ok) {
        return redirectTo(origin, redirectPath, { oauth: 'error', platform, reason: 'save_failed' });
      }
      return redirectTo(origin, redirectPath, { oauth: 'connected', platform });
    } catch {
      // Never log codes, tokens, or raw provider bodies.
      return redirectTo(origin, redirectPath, { oauth: 'error', platform, reason: 'exchange_failed' });
    }
  };
}

export default createOAuthCallbackHandler();
