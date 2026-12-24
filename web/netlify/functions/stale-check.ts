import { type AuthenticateFn, authenticateRequest } from './_lib/auth';
import { getConfig, getMissingSecrets } from './_lib/config';
import {
  configMissingResponse,
  errorResponse,
  jsonResponse,
  methodNotAllowed,
} from './_lib/response';
import {
  createSupabaseAdmin,
  type SupabaseAdminClient,
} from './_lib/supabaseAdmin';

export const STALE_JOB_MINUTES = 10;

export interface StaleCheckDeps {
  env?: NodeJS.ProcessEnv;
  authenticate?: AuthenticateFn;
  createAdmin?: (supabaseUrl: string, secretKey: string) => SupabaseAdminClient;
  fetchFn?: typeof fetch;
}

export function createStaleCheckHandler(deps: StaleCheckDeps = {}) {
  const createAdmin =
    deps.createAdmin ?? ((url, key) => createSupabaseAdmin(url, key, deps.fetchFn));

  return async (req: Request): Promise<Response> => {
    if (req.method.toUpperCase() !== 'POST') {
      return methodNotAllowed(['POST']);
    }

    const env = deps.env ?? process.env;
    const missing = getMissingSecrets(['SUPABASE_SECRET_KEY'], env);
    if (missing.length > 0) {
      return configMissingResponse(missing);
    }

    const config = getConfig(env);
    const supabaseSecretKey = config.supabaseSecretKey!;

    const authenticate =
      deps.authenticate ??
      ((r: Request) =>
        authenticateRequest(r, {
          supabaseUrl: config.supabaseUrl,
          apiKey: supabaseSecretKey,
          fetchFn: deps.fetchFn,
          env,
        }));

    const auth = await authenticate(req);
    if (!auth.ok) return auth.response;

    const admin = createAdmin(config.supabaseUrl, supabaseSecretKey);
    try {
      const interruptedCount = await admin.markStaleJobs(STALE_JOB_MINUTES);
      return jsonResponse({ interrupted_count: interruptedCount });
    } catch {
      return errorResponse('Could not check stale jobs right now.', 500);
    }
  };
}

export default createStaleCheckHandler();
