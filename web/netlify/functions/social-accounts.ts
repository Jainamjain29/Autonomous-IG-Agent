import { authenticateRequest } from './_lib/auth';
import {
  getConfig,
  getMissingSecrets,
  getPlatformOAuthConfigured,
  getSiteOrigin,
} from './_lib/config';
import {
  configMissingResponse,
  errorResponse,
  jsonResponse,
  methodNotAllowed,
  readJsonBody,
} from './_lib/response';
import {
  buildInstagramAuthorizeUrl,
  buildYouTubeAuthorizeUrl,
  generateOAuthState,
  getCallbackUrl,
  OAUTH_STATE_TTL_MS,
  sanitizeRedirectPath,
  type SocialPlatform,
} from './_lib/socialOAuth';

export interface SocialAccountsDeps {
  env?: NodeJS.ProcessEnv;
  fetchFn?: typeof fetch;
  authenticate?: typeof authenticateRequest;
}

const SAFE_SELECT =
  'id,user_id,platform,external_id,username,token_expires_at,token_refreshed_at,scopes,status,privacy_default,last_error,created_at,updated_at';

export function createSocialAccountsHandler(deps: SocialAccountsDeps = {}) {
  return async (req: Request): Promise<Response> => {
    const method = req.method.toUpperCase();
    if (!['GET', 'POST', 'DELETE'].includes(method)) {
      return methodNotAllowed(['GET', 'POST', 'DELETE']);
    }

    const env = deps.env ?? process.env;
    const missing = getMissingSecrets(['SUPABASE_SECRET_KEY'], env);
    if (missing.length > 0) {
      return configMissingResponse(missing);
    }

    const config = getConfig(env);
    const serviceKey = config.supabaseSecretKey!;
    const fetchImpl = deps.fetchFn ?? fetch;
    const auth = deps.authenticate
      ? await deps.authenticate(req, {
          supabaseUrl: config.supabaseUrl,
          apiKey: serviceKey,
          fetchFn: fetchImpl,
          env,
        })
      : await authenticateRequest(req, {
          supabaseUrl: config.supabaseUrl,
          apiKey: serviceKey,
          fetchFn: fetchImpl,
          env,
        });
    if (!auth.ok) return auth.response;

    const userId = auth.user.id;
    const restHeaders = {
      apikey: serviceKey,
      Authorization: `Bearer ${serviceKey}`,
      'Content-Type': 'application/json',
    };
    const configured = getPlatformOAuthConfigured(env);
    const origin = getSiteOrigin(req, env);

    if (method === 'GET') {
      const resp = await fetchImpl(
        `${config.supabaseUrl}/rest/v1/social_accounts?user_id=eq.${encodeURIComponent(userId)}&select=${SAFE_SELECT}`,
        { headers: restHeaders },
      );
      if (!resp.ok) {
        return errorResponse('Could not load connected accounts.', 500);
      }
      const accounts = (await resp.json()) as Array<Record<string, unknown>>;
      return jsonResponse({
        accounts,
        configured,
        callbacks: {
          instagram: getCallbackUrl(origin, 'instagram'),
          youtube: getCallbackUrl(origin, 'youtube'),
        },
      });
    }

    const body = await readJsonBody<Record<string, unknown>>(req);
    if (!body) {
      return errorResponse('Invalid JSON body.', 400);
    }
    const platform = String(body.platform ?? '').trim().toLowerCase() as SocialPlatform;
    if (platform !== 'instagram' && platform !== 'youtube') {
      return errorResponse('Choose instagram or youtube.', 400);
    }

    if (method === 'DELETE') {
      const resp = await fetchImpl(
        `${config.supabaseUrl}/rest/v1/social_accounts?user_id=eq.${encodeURIComponent(userId)}&platform=eq.${platform}`,
        {
          method: 'PATCH',
          headers: { ...restHeaders, Prefer: 'return=minimal' },
          body: JSON.stringify({
            status: 'disconnected',
            access_token_ciphertext: '',
            refresh_token_ciphertext: '',
            token_expires_at: null,
            last_error: '',
            updated_at: new Date().toISOString(),
          }),
        },
      );
      if (!resp.ok) {
        return errorResponse('Could not disconnect account.', 500);
      }
      return jsonResponse({ disconnected: true, platform });
    }

    const action = String(body.action ?? 'connect').trim().toLowerCase();
    if (action === 'update_privacy') {
      const privacy = String(body.privacy_default ?? 'private').trim().toLowerCase();
      if (!['private', 'unlisted', 'public'].includes(privacy)) {
        return errorResponse('Invalid privacy setting.', 400);
      }
      const resp = await fetchImpl(
        `${config.supabaseUrl}/rest/v1/social_accounts?user_id=eq.${encodeURIComponent(userId)}&platform=eq.${platform}`,
        {
          method: 'PATCH',
          headers: { ...restHeaders, Prefer: 'return=minimal' },
          body: JSON.stringify({
            privacy_default: privacy,
            updated_at: new Date().toISOString(),
          }),
        },
      );
      if (!resp.ok) {
        return errorResponse('Could not update privacy default.', 500);
      }
      return jsonResponse({ updated: true, platform, privacy_default: privacy });
    }

    // Start OAuth flow: create random single-use state tied to userId, 10-min TTL.
    if (!configured[platform]) {
      return jsonResponse({
        configured: false,
        message: 'Not set up yet',
      });
    }

    const { state, stateHash } = generateOAuthState();
    const redirectPath = sanitizeRedirectPath(
      typeof body.redirect_path === 'string' ? body.redirect_path : '/accounts',
    );
    const expiresAt = new Date(Date.now() + OAUTH_STATE_TTL_MS).toISOString();

    const insertResp = await fetchImpl(`${config.supabaseUrl}/rest/v1/oauth_states`, {
      method: 'POST',
      headers: { ...restHeaders, Prefer: 'return=minimal' },
      body: JSON.stringify({
        state_hash: stateHash,
        user_id: userId,
        platform,
        redirect_path: redirectPath,
        expires_at: expiresAt,
      }),
    });
    if (!insertResp.ok) {
      return errorResponse('Could not start connection. Please try again.', 500);
    }

    const callbackUrl = getCallbackUrl(origin, platform);
    const authorizeUrl =
      platform === 'instagram'
        ? buildInstagramAuthorizeUrl({
            clientId: config.igAppId!,
            redirectUri: callbackUrl,
            state,
          })
        : buildYouTubeAuthorizeUrl({
            clientId: config.googleClientId!,
            redirectUri: callbackUrl,
            state,
          });

    return jsonResponse({ configured: true, authorize_url: authorizeUrl });
  };
}

export default createSocialAccountsHandler();
