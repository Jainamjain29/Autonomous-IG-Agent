import { type AuthenticateFn, authenticateRequest } from './_lib/auth';
import { getConfig, getMissingSecrets } from './_lib/config';
import {
  configMissingResponse,
  errorResponse,
  jsonResponse,
  methodNotAllowed,
  readJsonBody,
} from './_lib/response';
import {
  createSupabaseAdmin,
  type SupabaseAdminClient,
} from './_lib/supabaseAdmin';

const CANCELLABLE_STATUSES = new Set([
  'QUEUED',
  'RUNNING',
  'WAITING_FOR_QUOTA',
]);

export interface CancelRunDeps {
  env?: NodeJS.ProcessEnv;
  authenticate?: AuthenticateFn;
  createAdmin?: (supabaseUrl: string, secretKey: string) => SupabaseAdminClient;
  fetchFn?: typeof fetch;
}

export function createCancelRunHandler(deps: CancelRunDeps = {}) {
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

    const body = await readJsonBody<{ run_id?: unknown }>(req);
    if (!body || typeof body.run_id !== 'string' || !body.run_id.trim()) {
      return errorResponse('run_id is required.', 400);
    }
    const runId = body.run_id.trim();
    const userId = auth.user.id;
    const admin = createAdmin(config.supabaseUrl, supabaseSecretKey);

    try {
      const run = await admin.getRun(runId, userId);
      if (!run) {
        return errorResponse('Run not found.', 404);
      }

      if (!CANCELLABLE_STATUSES.has(run.status)) {
        return errorResponse(
          'Only queued, running, or quota-paused runs can be cancelled.',
          409,
        );
      }

      const message = 'Cancelled by user.';
      const updatedRun = await admin.updateRunIfMatch(
        run.id,
        userId,
        { status: run.status },
        {
          status: 'CANCELLED',
          error_message: message,
        },
      );
      if (!updatedRun) {
        return errorResponse(
          'This Reel changed while cancelling. Please refresh and try again.',
          409,
        );
      }
      const cancelledJobs = await admin.cancelActiveJobsForRun(run.id, userId, message);

      return jsonResponse({
        ok: true,
        run: updatedRun,
        run_id: run.id,
        status: 'CANCELLED',
        cancelled_jobs: cancelledJobs,
      });
    } catch {
      return errorResponse('Could not cancel this Reel right now.', 500);
    }
  };
}

export default createCancelRunHandler();
