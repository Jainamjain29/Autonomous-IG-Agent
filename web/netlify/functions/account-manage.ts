import { authenticateRequest } from './_lib/auth';
import { getConfig, getMissingSecrets } from './_lib/config';
import {
  configMissingResponse,
  errorResponse,
  jsonResponse,
  methodNotAllowed,
  readJsonBody,
} from './_lib/response';

export const DELETE_CONFIRMATION_TEXT = 'DELETE MY ACCOUNT';

export interface AccountManageDeps {
  env?: NodeJS.ProcessEnv;
  fetchFn?: typeof fetch;
  authenticate?: typeof authenticateRequest;
}

const STORAGE_BUCKETS = ['reels', 'uploads', 'work'] as const;

async function deleteUserStorageFolder(
  supabaseUrl: string,
  headers: Record<string, string>,
  bucket: string,
  prefix: string,
  fetchImpl: typeof fetch,
  depth = 0,
): Promise<void> {
  if (depth > 5) return;
  const listResp = await fetchImpl(`${supabaseUrl}/storage/v1/object/list/${bucket}`, {
    method: 'POST',
    headers,
    body: JSON.stringify({ prefix, limit: 100, offset: 0 }),
  });
  if (!listResp.ok) return;
  const items = (await listResp.json()) as Array<{ name?: string; id?: string | null }>;
  if (!Array.isArray(items) || items.length === 0) return;

  const files: string[] = [];
  for (const item of items) {
    const name = String(item.name ?? '').replace(/^\/+|\/+$/g, '');
    if (!name) continue;
    const full = prefix ? `${prefix}/${name}` : name;
    if (!item.id) {
      await deleteUserStorageFolder(supabaseUrl, headers, bucket, full, fetchImpl, depth + 1);
    } else {
      files.push(full);
    }
  }
  if (files.length > 0) {
    await fetchImpl(`${supabaseUrl}/storage/v1/object/${bucket}`, {
      method: 'DELETE',
      headers,
      body: JSON.stringify({ prefixes: files }),
    });
  }
}

export function createAccountManageHandler(deps: AccountManageDeps = {}) {
  return async (req: Request): Promise<Response> => {
    const method = req.method.toUpperCase();
    if (method !== 'GET' && method !== 'DELETE') {
      return methodNotAllowed(['GET', 'DELETE']);
    }

    const env = deps.env ?? process.env;
    const missing = getMissingSecrets(['SUPABASE_SECRET_KEY'], env);
    if (missing.length > 0) return configMissingResponse(missing);

    const config = getConfig(env);
    const serviceKey = config.supabaseSecretKey!;
    const fetchImpl = deps.fetchFn ?? fetch;

    const auth = deps.authenticate
      ? await deps.authenticate(req, { supabaseUrl: config.supabaseUrl, apiKey: serviceKey, fetchFn: fetchImpl, env })
      : await authenticateRequest(req, { supabaseUrl: config.supabaseUrl, apiKey: serviceKey, fetchFn: fetchImpl, env });
    if (!auth.ok) return auth.response;

    const userId = auth.user.id;
    const uid = encodeURIComponent(userId);
    const headers = {
      apikey: serviceKey,
      Authorization: `Bearer ${serviceKey}`,
      'Content-Type': 'application/json',
    };

    if (method === 'GET') {
      // Export user's own data strictly WITHOUT API keys, tokens, or ciphertexts.
      const getTable = async (path: string) => {
        const resp = await fetchImpl(`${config.supabaseUrl}/rest/v1/${path}`, { headers });
        return resp.ok ? await resp.json() : [];
      };
      const [profiles, agentSettings, runs, characters, socialAccounts, publications, postMetrics, accountMetrics] =
        await Promise.all([
          getTable(`profiles?id=eq.${uid}&select=id,display_name,terms_accepted_at,age_confirmed,region_confirmed,created_at`),
          getTable(`agent_settings?user_id=eq.${uid}&select=agent,provider,model,backup_provider,backup_model,updated_at`),
          getTable(`runs?user_id=eq.${uid}&select=id,mode,topic,script,character_description,platforms,video_engine,voice,status,title,caption,hashtags,created_at,updated_at`),
          getTable(`characters?user_id=eq.${uid}&select=id,name,description,consent_confirmed,created_at`),
          getTable(`social_accounts?user_id=eq.${uid}&select=platform,external_id,username,status,privacy_default,token_expires_at`),
          getTable(`publications?user_id=eq.${uid}&select=run_id,platform,status,external_post_id,permalink,privacy,published_at`),
          getTable(`post_metrics?user_id=eq.${uid}&select=platform,external_post_id,posted_at,views,likes,comments,shares,saves,reach`),
          getTable(`account_metrics_daily?user_id=eq.${uid}&select=platform,metric_date,followers_count,reach,views,profile_views`),
        ]);

      return jsonResponse({
        exported_at: new Date().toISOString(),
        user_id: userId,
        email: auth.user.email ?? '',
        profiles,
        agent_settings: agentSettings,
        runs,
        characters,
        social_accounts: socialAccounts,
        publications,
        post_metrics: postMetrics,
        account_metrics_daily: accountMetrics,
      });
    }

    // DELETE: require exact typed confirmation.
    const body = await readJsonBody<{ confirmation?: string }>(req);
    if ((body?.confirmation ?? '').trim() !== DELETE_CONFIRMATION_TEXT) {
      return errorResponse(`Type "${DELETE_CONFIRMATION_TEXT}" to confirm account deletion.`, 400);
    }

    // 1. Remove user's storage files in all buckets.
    for (const bucket of STORAGE_BUCKETS) {
      await deleteUserStorageFolder(config.supabaseUrl, headers, bucket, userId, fetchImpl);
    }

    // 2. Disconnect & wipe social account tokens, then remove user rows explicitly.
    await fetchImpl(`${config.supabaseUrl}/rest/v1/social_accounts?user_id=eq.${uid}`, {
      method: 'DELETE',
      headers,
    });
    for (const tbl of [
      'insight_suggestions',
      'account_metrics_daily',
      'post_metrics',
      'publications',
      'quota_events',
      'oauth_states',
      'api_keys',
      'jobs',
      'runs',
      'characters',
      'agent_settings',
    ]) {
      await fetchImpl(`${config.supabaseUrl}/rest/v1/${tbl}?user_id=eq.${uid}`, {
        method: 'DELETE',
        headers,
      });
    }
    await fetchImpl(`${config.supabaseUrl}/rest/v1/profiles?id=eq.${uid}`, {
      method: 'DELETE',
      headers,
    });

    // 3. Delete Supabase Auth login.
    const delAuth = await fetchImpl(`${config.supabaseUrl}/auth/v1/admin/users/${uid}`, {
      method: 'DELETE',
      headers,
    });
    if (!delAuth.ok && delAuth.status !== 404) {
      return errorResponse('Could not finish deleting login. Contact support.', 500);
    }

    return jsonResponse({ deleted: true });
  };
}

export default createAccountManageHandler();
