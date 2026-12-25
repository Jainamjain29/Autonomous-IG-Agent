import { authenticateRequest } from './_lib/auth';
import {
  getAllMissingSecretNames,
  getConfig,
  getMissingSecrets,
  getSiteOrigin,
} from './_lib/config';
import {
  configMissingResponse,
  errorResponse,
  jsonResponse,
  methodNotAllowed,
} from './_lib/response';
import { getCallbackUrl } from './_lib/socialOAuth';

export interface AdminStatsDeps {
  env?: NodeJS.ProcessEnv;
  fetchFn?: typeof fetch;
  authenticate?: typeof authenticateRequest;
}

export function createAdminStatsHandler(deps: AdminStatsDeps = {}) {
  return async (req: Request): Promise<Response> => {
    if (req.method.toUpperCase() !== 'GET') return methodNotAllowed(['GET']);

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

    // Strict admin gate: everyone else gets 404 (hides existence of admin page).
    if (!config.adminUserIds.includes(auth.user.id)) {
      return errorResponse('Not found.', 404);
    }

    const resp = await fetchImpl(`${config.supabaseUrl}/rest/v1/rpc/get_admin_stats`, {
      method: 'POST',
      headers: {
        apikey: serviceKey,
        Authorization: `Bearer ${serviceKey}`,
        'Content-Type': 'application/json',
      },
      body: '{}',
    });
    const stats = resp.ok
      ? ((await resp.json()) as Record<string, unknown>)
      : {
          user_count: 0,
          jobs_by_status: {},
          recent_failures: [],
          total_storage_bytes: 0,
          top_storage_owners: [],
        };

    const origin = getSiteOrigin(req, env);
    return jsonResponse({
      user_count: stats.user_count ?? 0,
      jobs_by_status: stats.jobs_by_status ?? {},
      recent_failures: stats.recent_failures ?? [],
      total_storage_bytes: stats.total_storage_bytes ?? 0,
      top_storage_owners: stats.top_storage_owners ?? [],
      missing_secrets: getAllMissingSecretNames(env),
      callbacks: {
        instagram: getCallbackUrl(origin, 'instagram'),
        youtube: getCallbackUrl(origin, 'youtube'),
      },
    });
  };
}

export default createAdminStatsHandler();
